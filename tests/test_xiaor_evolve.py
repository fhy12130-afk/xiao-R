"""Offline regressions for Xiaor releases, reviews, profiles, commands and alerts."""

import contextlib
import datetime
import importlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLUSTER = ROOT / "xiaor-cluster"
ROUTER = CLUSTER / "router-core"
with mock.patch.object(sys, "path", [str(ROUTER), *sys.path]):
    runner = importlib.import_module("xiaor-cluster.evolve.evolver_runner")
review_gate = runner.gate
release_mgr = runner.releases


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        prev_tests = sys.modules.get("tests")
        path_patch = mock.patch.object(sys, "path", [str(ROUTER), *sys.path])
        path_patch.start()

        def _restore_sys():
            path_patch.stop()
            if prev_tests is None:
                cur = sys.modules.get("tests")
                cur_file = getattr(cur, "__file__", "") or ""
                if cur_file and Path(cur_file).resolve().is_relative_to(ROUTER.resolve()):
                    sys.modules.pop("tests", None)
            else:
                sys.modules["tests"] = prev_tests

        self.addCleanup(_restore_sys)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.router = self.home / "router"
        self.evolve = self.router / "evolve"
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XIAOR_HOME": str(self.home),
                "XIAOR_CONFIG": str(self.router / "xiaor.yaml"),
                "PATH": str(Path(sys.executable).parent)
                + os.pathsep
                + os.environ["PATH"],
                "XIAOR_SKIP_SYSTEMCTL": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)


class ReleaseFixture(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.scripts = CLUSTER / "evolve"
        self.candidate = self.home / "candidate"
        self.candidate.mkdir()

    def init_baseline(self, real_core=False):
        core = self.router / "core"
        if real_core:
            shutil.copytree(
                ROUTER,
                core,
                ignore=shutil.ignore_patterns("__pycache__", "state", ".git"),
            )
        else:
            core.mkdir(parents=True)
            (core / "version.txt").write_text("original\n")
        (core / "state").mkdir()
        (core / "state/marker").write_text("persistent")
        release_mgr.init_layout(self.home, sha="baseline")
        self.write_policy(stage="P4")

    def deploy_drill(self, sha="candidate", module="patrol.py"):
        (self.candidate / "version.txt").write_text(sha + "\n")
        return release_mgr.deploy(
            self.home,
            self.candidate,
            sha,
            proposal_id="probe-1",
            modules=[module],
            allow_outside_window=True,
            allow_unreviewed=True,
        )

    def review_decision(self, **overrides):
        decision = {
            "kind": "code",
            "id": "probe-1",
            "decision": "approved",
            "verdict": "approved",
            "publishable": True,
            "mock": False,
            "simulated": False,
            "tree_sha256": release_mgr.compute_tree_sha256(self.candidate),
            "reviewed_engines": ["gemini-agy", "agy-claude"],
            "tested_on": "unit-host",
            **overrides,
        }
        path = self.evolve / "reviews/probe-1/decision.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(decision))
        return path

    def publish(self, decision=None, module="version.txt"):
        return release_mgr.deploy(
            self.home,
            self.candidate,
            "candidate",
            proposal_id="probe-1",
            modules=[module],
            allow_outside_window=True,
            review_decision_path=decision,
        )

    def alert_rows(self):
        return read_jsonl(self.evolve / "alerts.jsonl")

    def write_policy(self, *, stage=None, **quotas):
        policy = release_mgr.load_policy(self.home)
        if stage is not None:
            policy["stage"] = stage
        policy["quotas"].update(quotas)
        (self.router / "protected/policy.json").write_text(json.dumps(policy))


class TestReleaseManagement(ReleaseFixture):
    def test_worktrees_excluded_from_new_release_and_tolerated_on_legacy_lkg(self):
        self.init_baseline()
        self.assertIs(release_mgr._ignored("worktrees"), True)
        (self.candidate / "worktrees").mkdir()
        self.deploy_drill()
        release_mgr.promote(self.home)
        lkg = (self.router / "lkg").resolve()
        self.assertFalse((lkg / "worktrees").exists())
        # Older installed releases can still contain this unindexed directory.
        lkg.chmod(0o755)
        (lkg / "worktrees").mkdir()
        target = self.home / "reviewed"
        target.mkdir()
        (target / "version.txt").write_text("next\n")
        patch = "--- a/version.txt\n+++ b/version.txt\n@@ -1 +1 @@\n-candidate\n+next\n"
        review_gate._verify_patch_tree(self.home, target, patch)
        (lkg / "unexpected").mkdir()
        with self.assertRaisesRegex(review_gate.StaticBlock, "unindexed directory"):
            review_gate._verify_patch_tree(self.home, target, patch)

    def test_explicit_release_quota_enforced_inside_deploy(self):
        self.init_baseline()
        self.write_policy(max_releases_per_night=1)
        self.deploy_drill("first")
        release_mgr.promote(self.home)
        with self.assertRaisesRegex(ValueError, "daily release quota"):
            self.deploy_drill("second")

    def test_nested_worktrees_is_hashed_staged_deployed_and_verified(self):
        self.init_baseline()
        self.assertFalse(release_mgr._ignored("worktrees", at_root=False))
        relative = "pkg/worktrees/feature.txt"
        feature = self.candidate / relative
        feature.parent.mkdir(parents=True)
        feature.write_text("included")
        (self.candidate / "worktrees").mkdir()
        scratch = self.candidate / "worktrees/ignored.txt"
        before = release_mgr.compute_tree_sha256(self.candidate)
        scratch.write_text("scratch")
        self.assertEqual(release_mgr.compute_tree_sha256(self.candidate), before)
        feature.write_text("changed")
        self.assertNotEqual(release_mgr.compute_tree_sha256(self.candidate), before)
        (self.candidate / "router_core.py").write_text(
            'from pathlib import Path\n'
            'assert not Path("worktrees").exists()\n'
            'assert Path("pkg/worktrees/feature.txt").read_text() == "changed"\n'
            'print("pong", Path.cwd().name, "ok")\n'
        )
        with mock.patch.dict(os.environ, XIAOR_ALLOW_LOCAL_STAGING="1"):
            result = runner.test_candidate(self.candidate)
        self.assertTrue(result["ok"], result["output"])
        self.deploy_drill()
        release_mgr.promote(self.home)
        lkg = (self.router / "lkg").resolve()
        self.assertFalse((lkg / "worktrees").exists())
        self.assertEqual((lkg / relative).read_text(), "changed")
        target = self.home / "reviewed"
        runner.export_tree(self.router / "core-repo", "HEAD", target)
        self.assertTrue(runner.matches_release(target, lkg))
        self.assertEqual((target / relative).read_text(), "changed")
        (target / "version.txt").write_text("next\n")
        patch = "--- a/version.txt\n+++ b/version.txt\n@@ -1 +1 @@\n-candidate\n+next\n"
        review_gate._verify_patch_tree(self.home, target, patch)
        (lkg / relative).chmod(0o644)
        (lkg / relative).write_text("unreviewed")
        with self.assertRaisesRegex(review_gate.StaticBlock, "differs from git evidence"):
            review_gate._verify_patch_tree(self.home, target, patch)

    def test_private_exec_mode_sealed_release_matches_git_export_baseline(self):
        self.init_baseline()
        script = self.candidate / "patrol.py"
        script.write_text("#!/usr/bin/env python3\nprint('ok')\n")
        script.chmod(0o700)
        self.deploy_drill("private-exec")
        release_mgr.promote(self.home)
        lkg = (self.router / "lkg").resolve()
        # Sealed snapshot strips write bits -> 0o500 while git export yields 0o755.
        self.assertEqual((lkg / "patrol.py").stat().st_mode & 0o777, 0o500)
        target = self.home / "exported-base"
        runner.export_tree(self.router / "core-repo", "HEAD", target)
        self.assertEqual((target / "patrol.py").stat().st_mode & 0o777, 0o755)
        self.assertTrue(runner.matches_release(target, lkg))
        self.assertEqual(
            release_mgr.compute_tree_sha256(target),
            release_mgr.compute_tree_sha256(lkg),
        )
        # Non-executable vs executable must still hash differently.
        (target / "patrol.py").chmod(0o644)
        self.assertFalse(runner.matches_release(target, lkg))

    def test_quota_type_errors_block_new_deployments_but_not_status(self):
        self.init_baseline()
        policy = release_mgr.load_policy(self.home)
        for quotas in ([], None, {"max_proposals_per_night": True}, {"max_releases_per_night": 1.5}):
            with self.subTest(quotas=quotas):
                (self.router / "protected/policy.json").write_text(json.dumps({**policy, "quotas": quotas}))
                self.assertEqual(release_mgr.get_status(self.home)["stage"], "P4")
                with self.assertRaisesRegex(ValueError, "must be"):
                    self.deploy_drill()
                self.assertEqual(release_mgr.get_status(self.home)["current"], "baseline")

    def test_migration_preserves_backup_shared_state_and_is_idempotent(self):
        self.init_baseline()
        release = self.router / "releases/baseline"
        backup = self.router / "core.bak-20261211-evolve"
        for name, target in {
            "current": "releases/baseline",
            "lkg": "releases/baseline",
            "core": "current",
        }.items():
            self.assertEqual(os.readlink(self.router / name), target)
        self.assertEqual(os.readlink(release / "state"), "../../state")
        self.assertFalse((self.router / "state").is_symlink())
        self.assertFalse(backup.is_symlink())
        self.assertEqual((release / "version.txt").read_text(), "original\n")
        self.assertEqual((backup / "version.txt").read_text(), "original\n")
        self.assertEqual((self.router / "state/marker").read_text(), "persistent")
        (self.router / "core/state/marker").write_text("updated")
        history = (self.evolve / "releases.jsonl").read_bytes()
        release_mgr.init_layout(self.home)
        self.assertEqual((self.router / "state/marker").read_text(), "updated")
        self.assertEqual((backup / "state/marker").read_text(), "persistent")
        self.assertEqual((self.evolve / "releases.jsonl").read_bytes(), history)
        self.assertEqual(list((self.router / "releases").iterdir()), [release])
        self.assertEqual(list(self.router.glob("core.bak-*")), [backup])

    def test_interrupted_atomic_switch_recovers_complete_release(self):
        self.init_baseline()
        current = self.router / "current"
        replace = os.replace

        def interrupt_switch(src, dst):
            if Path(dst) == current:
                self.assertEqual(current.readlink(), Path("releases/baseline"))
                self.assertEqual(Path(src).readlink(), Path("releases/candidate"))
                raise OSError("simulated interruption before pointer swap")
            return replace(src, dst)

        with (
            mock.patch.object(release_mgr.os, "replace", side_effect=interrupt_switch),
            self.assertRaisesRegex(OSError, "simulated interruption"),
        ):
            self.deploy_drill()
        self.assertEqual(current.readlink(), Path("releases/baseline"))
        status = release_mgr.get_status(self.home)
        self.assertEqual((status["current"], status["lkg"]), ("candidate", "baseline"))
        self.assertEqual((current / "state").readlink(), Path("../../state"))
        observation = json.loads((self.evolve / "observe.json").read_text())
        self.assertTrue(observation["active"])
        self.assertEqual(
            (observation["sha"], observation["prev_lkg"]), ("candidate", "baseline")
        )
        self.assertEqual((current / "version.txt").read_text(), "candidate\n")

    def test_retention_keeps_latest_releases_and_older_lkg(self):
        self.init_baseline()
        self.write_policy(keep_releases=2, max_releases_per_night=5)
        for sha in ("version-1", "version-2", "version-3"):
            self.deploy_drill(sha, module=sha)
            if sha != "version-3":
                release_mgr.rollback(self.home, reason="test rollout")
        self.assertEqual(
            {p.name for p in (self.router / "releases").iterdir()},
            {"baseline", "version-2", "version-3"},
        )
        self.assertEqual((self.router / "lkg").resolve().name, "baseline")
        self.assertEqual((self.router / "current").resolve().name, "version-3")

    def test_invalid_release_identifiers_are_rejected_before_deploy(self):
        self.init_baseline()
        for sha in ("..", "../escape", "sub/dir", str(self.home / "escape")):
            with self.subTest(sha=sha):
                with self.assertRaises(ValueError):
                    release_mgr.validate_sha(sha)
                with self.assertRaises(ValueError):
                    self.deploy_drill(sha)
        self.assertEqual(os.readlink(self.router / "current"), "releases/baseline")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])

    def test_frozen_and_out_of_window_deploys_leave_baseline_stable(self):
        self.init_baseline()
        release_mgr.set_flag(self.home, "frozen", True)
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.deploy_drill()
        release_mgr.set_flag(self.home, "frozen", False)
        policy = release_mgr.load_policy(self.home)
        # An empty interval is closed regardless of the machine's wall clock.
        policy["publish_window"].update(start="04:00", end="04:00")
        (self.router / "protected/policy.json").write_text(json.dumps(policy))
        with self.assertRaisesRegex(ValueError, "outside publish window"):
            release_mgr.deploy(self.home, self.candidate, "candidate")
        self.assertEqual(
            (self.router / "current").resolve(), (self.router / "lkg").resolve()
        )
        self.assertFalse((self.router / "releases/candidate").exists())
        self.assertFalse(release_mgr.get_observe(self.home)["active"])

    def test_two_rollbacks_in_seven_days_open_only_affected_module(self):
        self.init_baseline()
        self.write_policy(max_releases_per_night=5)
        now = time.time()
        for index, age_days in enumerate((14, 6, 0)):
            sha = f"attempt-{index}"
            self.deploy_drill(sha)
            with mock.patch.object(
                release_mgr.time, "time", return_value=now - age_days * 86400
            ):
                release_mgr.rollback(self.home, reason="probe failed")
            self.assertEqual(os.readlink(self.router / "current"), "releases/baseline")
            self.assertFalse(release_mgr.get_observe(self.home)["active"])
            self.assertEqual(
                release_mgr.is_module_circuit_open(self.home, "patrol.py"), index == 2
            )
        alerts = self.alert_rows()
        self.assertEqual(
            [row["level"] for row in alerts if row["kind"] == "rollback"],
            ["critical"] * 3,
        )
        self.assertEqual(
            [row["body"] for row in alerts if row["kind"] == "circuit_open"],
            ["patrol.py"],
        )
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.deploy_drill("blocked")
        self.assertFalse((self.router / "releases/blocked").exists())
        self.deploy_drill("unaffected", module="mobile.py")

    def test_promote_records_local_commit_and_leaves_remote_refs_unchanged(self):
        self.init_baseline()
        repo = self.router / "core-repo"
        remote = self.home / "upstream.git"

        def git(directory, *args):
            return subprocess.run(
                ["git", "-C", directory, *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            ).stdout.strip()

        git(self.home, "init", "--bare", "--quiet", str(remote))
        git(repo, "remote", "add", "origin", str(remote))
        branch = git(repo, "symbolic-ref", "HEAD")
        baseline = git(repo, "rev-parse", "HEAD")
        git(repo, "push", "--quiet", "-u", "origin", branch)
        (self.candidate / "version.txt").write_text("candidate\n")
        self.publish(self.review_decision())
        record = release_mgr.promote(
            self.home, review_meta={"tested_on": "unverified-host"}
        )
        self.assertEqual(os.readlink(self.router / "current"), "releases/candidate")
        self.assertEqual(os.readlink(self.router / "lkg"), "releases/candidate")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])
        self.assertEqual(git(repo, "rev-parse", "HEAD"), record["commit"])
        self.assertEqual(git(repo, "rev-parse", "HEAD^"), baseline)
        self.assertEqual(git(remote, "rev-parse", branch), baseline)
        self.assertEqual(git(repo, "show", "HEAD:version.txt"), "candidate")
        trailers = git(repo, "show", "-s", "--format=%(trailers)", "HEAD").splitlines()
        self.assertIn("Xiaor-Evolve: probe-1", trailers)
        self.assertIn("Reviewed-by: gemini-agy, agy-claude", trailers)
        self.assertIn("Tested-on: unit-host", trailers)


class TestReleaseApproval(ReleaseFixture):
    def setUp(self):
        super().setUp()
        self.init_baseline()
        self.write_policy(stage="P3")
        shutil.copyfile(
            self.router / "current/version.txt", self.candidate / "version.txt"
        )
        (self.candidate / "patrol.py").write_text("enabled = True\n")
        self.initial_history = (self.evolve / "releases.jsonl").read_bytes()

    def assert_refused(self, decision, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.publish(decision, module="patrol.py")
        self.assertEqual(
            (self.router / "current").readlink(), Path("releases/baseline")
        )
        self.assertEqual((self.router / "lkg").readlink(), Path("releases/baseline"))
        self.assertFalse(release_mgr.get_observe(self.home)["active"])
        self.assertEqual(
            (self.evolve / "releases.jsonl").read_bytes(), self.initial_history
        )
        self.assertFalse((self.router / "releases/candidate").exists())

    def test_missing_or_pending_decision_cannot_publish(self):
        self.assert_refused(None, "review decision required")
        self.assert_refused(self.review_decision(decision="pending_user"), "approved")

    def test_approved_simulated_or_mock_decision_cannot_publish(self):
        for flag in ("simulated", "mock"):
            with self.subTest(flag=flag):
                self.assert_refused(self.review_decision(**{flag: True}), "non-mock")

    def test_candidate_edited_after_approval_cannot_publish(self):
        reviewed = self.review_decision()
        (self.candidate / "patrol.py").write_text("enabled = False\n")
        self.assert_refused(reviewed, "tree_sha256 mismatch")

    def test_p1_rejects_code_even_with_valid_approval(self):
        decision = self.review_decision()
        self.write_policy(stage="P1")
        self.assert_refused(decision, "stage policy")
        self.write_policy(stage="P3")
        self.publish(decision, module="patrol.py")
        self.assertEqual(
            (self.router / "current/patrol.py").read_text(), "enabled = True\n"
        )


class TestPingProtocol(ReleaseFixture):
    def setUp(self):
        super().setUp()
        core = self.router / "core"
        core.mkdir(parents=True)
        (core / "router_core.py").write_text('print("ERROR: no pong received")\n')

    def test_rejects_error_message_containing_pong(self):
        self.assertFalse(release_mgr.run_ping(self.home))

    def test_only_valid_reply_from_expected_release_is_healthy(self):
        probe = self.router / "core/router_core.py"
        stamp = "2026-12-11T07:00:00+00:00"
        valid = f"pong candidate {stamp}"
        for stdout, stderr, healthy in (
            (valid, "", True),
            (f"pong baseline {stamp}", "", False),
            (valid, "ERROR in background service", False),
            ("waiting for pong", "", False),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                probe.write_text(
                    f"import sys\nprint({stdout!r})\nsys.stderr.write({stderr!r})\n"
                )
                self.assertEqual(
                    release_mgr.run_ping(self.home, expected_sha="candidate"), healthy
                )


class TestHealthScripts(ReleaseFixture):
    def run_script(self, name, *args, rc=0):
        result = subprocess.run(
            [str(self.scripts / name), *args],
            text=True,
            capture_output=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, rc, (result.stdout, result.stderr))
        return result.stdout.strip()

    def start_observation(self, broken=False):
        self.init_baseline(real_core=True)
        shutil.copytree(
            self.router / "core.bak-20261211-evolve",
            self.candidate,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("state"),
        )
        if broken:
            (self.candidate / "router_core.py").write_text('print("unavailable")\n')
        self.deploy_drill()
        self.heartbeat = self.router / "state/heartbeat.json"
        self.heartbeat.write_text(
            json.dumps({"ts": time.time(), "release": "candidate"})
        )

    def health(self, rc=0):
        return json.loads(self.run_script("health_check.sh", "--json", rc=rc))

    def assert_rolled_back(self, reason):
        self.assertEqual(os.readlink(self.router / "current"), "releases/baseline")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])
        (rollback,) = [
            r
            for r in self.alert_rows()
            if (r["kind"], r["level"]) == ("rollback", "critical")
        ]
        self.assertIn(reason, rollback["body"])
        (replay,) = [
            r
            for r in self.alert_rows()
            if (r["kind"], r["level"]) == ("rollback", "info")
        ]
        self.assertIn("/ping pong", replay["body"])

    def test_inactive_checks_leave_no_probe_or_health_lock(self):
        marker = self.home / "probe-ran"
        os.environ["XIAOR_PING_CMD"] = "touch " + shlex.quote(str(marker))
        # Before the observer is installed, the default check exits in the shell.
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python3"
        python.write_text("#!/bin/sh\nexit 23\n")
        python.chmod(0o755)
        with mock.patch.dict(
            os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"]
        ):
            self.assertEqual(self.run_script("health_check.sh"), "")
        self.assertFalse(self.router.exists())
        self.init_baseline()
        self.assertEqual(self.run_script("health_check.sh"), "")
        self.assertFalse((self.evolve / ".health.lock").exists())
        self.assertFalse(marker.exists())

    def test_healthy_probe_then_automatic_promotion(self):
        self.start_observation()
        heartbeat = self.heartbeat.read_bytes()
        self.assertEqual(self.health()["status"], "healthy")
        self.assertEqual(self.heartbeat.read_bytes(), heartbeat)
        self.assertEqual(os.readlink(self.router / "lkg"), "releases/baseline")
        release_mgr.update_observe(self.home, {"deadline_at": time.time() - 1})
        self.assertEqual(self.health()["status"], "promoted")
        self.assertEqual(os.readlink(self.router / "lkg"), "releases/candidate")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])

    def test_bad_candidate_retries_rolls_back_and_restores_live_ping(self):
        self.start_observation(broken=True)
        first = self.health()
        self.assertEqual(
            (first["status"], first["consecutive_ping_fails"]), ("ping_retry", 1)
        )
        self.assertEqual(os.readlink(self.router / "current"), "releases/candidate")
        self.assertEqual(self.alert_rows(), [])
        second = self.health(rc=1)
        self.assertEqual(
            (second["status"], second["consecutive_ping_fails"]), ("failed", 2)
        )
        self.assert_rolled_back("/ping failed 2 consecutive checks")
        response = subprocess.check_output(
            [sys.executable, self.router / "core/router_core.py", "cmd", "/ping"],
            text=True,
            timeout=15,
        )
        self.assertEqual(response.split()[:2], ["pong", "baseline"])

    def test_fifth_new_error_triggers_rollback_excluding_predeployment_log(self):
        log = self.router / "logs/wechat.log"
        log.parent.mkdir(parents=True)
        log.write_text("ERROR historical\n" * 6)
        self.start_observation()
        with log.open("a") as stream:
            stream.write("Traceback\nERROR\n" * 2)
        healthy = self.health()
        self.assertEqual((healthy["status"], healthy["new_errors"]), ("healthy", 4))
        with log.open("a") as stream:
            stream.write("Traceback\n")
        self.assertEqual(self.health(rc=1)["failures"], ["5 new error log lines"])
        self.assert_rolled_back("5 new error log lines")

    def test_stale_service_heartbeat_rolls_back_despite_working_ping(self):
        self.start_observation()
        self.heartbeat.write_text(
            json.dumps({"ts": time.time() - 181, "release": "candidate"})
        )
        self.assertEqual(self.health(rc=1)["failures"], ["heartbeat stale or invalid"])
        self.assert_rolled_back("heartbeat stale or invalid")

    def test_invalid_quotas_cannot_block_health_checks_or_rollback(self):
        self.start_observation()
        self.write_policy(max_proposals_per_night="old", max_releases_per_night={"limit": 1})
        self.assertEqual(release_mgr.get_status(self.home)["current"], "candidate")
        self.assertEqual(self.health()["status"], "healthy")
        self.heartbeat.unlink()
        self.assertEqual(self.health(rc=1)["failures"], ["heartbeat missing or invalid"])
        self.assert_rolled_back("heartbeat missing or invalid")

    def test_rollback_debounce_expires_after_sixty_seconds(self):
        self.start_observation()
        self.run_script("rollback.sh", "--skip-restart")
        before = self.alert_rows()
        records = self.evolve / "releases.jsonl"
        history = records.read_bytes()
        stamp = self.evolve / "last_rollback.json"
        data = json.loads(stamp.read_text())
        stamp.write_text(json.dumps({**data, "ts": time.time() - 55}))
        self.assertIn("debounced", self.run_script("rollback.sh", "--skip-restart"))
        self.assertEqual(records.read_bytes(), history)
        self.assertEqual(self.alert_rows(), before)
        stamp.write_text(json.dumps({**data, "ts": time.time() - 61}))
        self.run_script("rollback.sh", "--skip-restart")
        self.assertEqual(
            json.loads(records.read_text().splitlines()[-1])["event"], "already_at_lkg"
        )
        self.assertEqual(len(self.alert_rows()), len(before) + 1)

    def test_persistent_lkg_failure_notifies_once_without_restarting_services(self):
        self.init_baseline()
        calls = self.home / "systemctl.calls"
        fake = self.home / "systemctl"
        fake.write_text('#!/bin/sh\necho "$@" >> "$XIAOR_HOME/systemctl.calls"\n')
        fake.chmod(0o755)
        # Let restart attempts reach the recording stub rather than masking them
        # with the skip flag. The baseline fixture has no working router_core.py.
        with mock.patch.dict(
            os.environ,
            XIAOR_SKIP_SYSTEMCTL="0",
            PATH=str(self.home) + os.pathsep + os.environ["PATH"],
        ):
            for _ in range(3):
                self.run_script("rollback.sh", "--reason", "persistent LKG fault")
        alerts = self.alert_rows()
        self.assertEqual(
            [(a["kind"], a["level"]) for a in alerts], [("health_fail", "critical")]
        )
        self.assertIn("persistent LKG fault", alerts[0]["body"])
        self.assertFalse(calls.exists())
        self.assertEqual(
            (self.router / "current").readlink(), Path("releases/baseline")
        )

    def test_stale_sha_or_epoch_cannot_rollback_a_later_deployment(self):
        self.init_baseline()
        self.write_policy(max_releases_per_night=2)
        first = self.deploy_drill("first")
        release_mgr.rollback(self.home, reason="first deployment failed")
        second = self.deploy_drill("second")
        self.assertGreater(second["deploy_epoch"], first["deploy_epoch"])
        history = (self.evolve / "releases.jsonl").read_bytes()
        alerts = self.alert_rows()
        for sha, epoch in (
            (second["sha"], first["deploy_epoch"]),
            (first["sha"], second["deploy_epoch"]),
        ):
            with self.subTest(sha=sha, epoch=epoch):
                with self.assertRaisesRegex(ValueError, "changed"):
                    release_mgr.rollback(
                        self.home, expected_sha=sha, expected_epoch=epoch
                    )
                message = self.run_script(
                    "rollback.sh", "--expected-sha", sha, "--expected-epoch", str(epoch)
                )
                self.assertIn("superseded", message)
                self.assertEqual((self.router / "current").resolve().name, "second")
                self.assertEqual(release_mgr.get_observe(self.home), second)
                self.assertEqual((self.evolve / "releases.jsonl").read_bytes(), history)
                self.assertEqual(self.alert_rows(), alerts)
        result = release_mgr.rollback(
            self.home, expected_sha=second["sha"], expected_epoch=second["deploy_epoch"]
        )
        self.assertEqual(result["sha"], second["sha"])
        self.assertEqual((self.router / "current").resolve().name, "baseline")

    def test_corrupt_audit_lines_preserve_readable_history_and_allow_rollback(self):
        self.start_observation()
        initial = release_mgr.read_audit(self.home)
        old_alert = release_mgr.append_alert(
            self.home, "warning", "health_fail", "earlier", "readable"
        )
        invalid = b'{"id": 123}\n\xff\n{"incomplete":'
        logs = [self.evolve / name for name in ("alerts.jsonl", "releases.jsonl")]
        for path in logs:
            with path.open("ab") as log:
                log.write(invalid)
        self.run_script(
            "rollback.sh", "--reason", "fault with damaged log", "--skip-restart"
        )
        self.assertEqual(
            (self.router / "current").readlink(), Path("releases/baseline")
        )
        self.assertFalse(release_mgr.get_observe(self.home)["active"])
        records = release_mgr.read_audit(self.home)
        self.assertEqual(records[:-1], initial)
        self.assertEqual(
            (records[-1]["event"], records[-1]["sha"]), ("rollback", "candidate")
        )
        alerts = release_mgr.list_alerts(self.home)
        self.assertIn(old_alert, alerts)
        self.assertEqual(
            sorted(a["level"] for a in alerts if a["kind"] == "rollback"),
            ["critical", "info"],
        )
        for path in logs:
            self.assertIn(invalid, path.read_bytes())


def gate_proposal(module):
    return (
        "来源：回滚诊断\n期望行为：列出可用贴纸\n"
        f"涉及模块：{module}\n验收标准：返回已配置的贴纸\n风险等级：low\n"
    )


class ReviewGateTests(IsolatedHome):
    def evidence(self, identifier, path="stickers.py", change="enabled = True"):
        review = self.evolve / "reviews" / identifier
        review.mkdir(parents=True)
        (review / "req.json").write_text(
            json.dumps(
                {
                    "requirement": "Enable configured stickers",
                    "tests": {"ok": True},
                }
            ),
            encoding="utf-8",
        )
        (review / "diff.patch").write_text(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1 +1 @@\n-enabled = False\n+{change}\n",
            encoding="utf-8",
        )
        return review

    def test_low_or_missing_quota_uses_api(self):
        for bucket in ("3p-weekly", "3p-5h"):
            other = "3p-weekly" if bucket == "3p-5h" else "3p-5h"
            for remaining in (0.30, 0.29, None):
                with self.subTest(bucket=bucket, remaining=remaining):
                    usage = {other: 1.0}
                    if remaining is not None:
                        usage[bucket] = remaining
                    self.assertEqual(
                        review_gate.choose_blind_engine(usage), "claude-api"
                    )

    def test_high_quota_engine_identifier(self):
        usage = {"3p-weekly": 0.31, "3p-5h": 0.31}
        self.assertEqual(review_gate.choose_blind_engine(usage), "agy-claude")

    def test_review_persists_only_safe_envelope_and_stderr_diagnostics(self):
        review = self.evidence("failed-review")
        quota = "本地配额上限（batch）：5h 73/不限，24h 120/120"
        secret = "sk-" + "x" * 200
        stdout = "ignored first line\n" + json.dumps({
            "ok": False, "status": "rate_limited", "error": f"{quota} API_KEY={secret}",
            "text": "private prompt",
        }) + "\n\n"
        stderr = f"Authorization: Bearer {secret}\nsh: 1: exec: /home/fhy/opt/agy/agy: Argument list too long"
        with (
            mock.patch.object(review_gate, "_usage", return_value={"3p-weekly": 1, "3p-5h": 1}),
            mock.patch.object(review_gate, "_run_subprocess_pg", side_effect=[
                (1, stdout, "Permission denied"), (126, "unparseable output", stderr),
            ]),
        ):
            decision = review_gate.run_review(self.home, "code", review)
        self.assertEqual(decision["decision"], "pending_user")
        for filename, engine, reason in (
            ("gemini.json", "gemini-agy", f"rate_limited ({quota})"),
            ("claude.json", "agy-claude", "Argument list too long"),
        ):
            result = json.loads((review / filename).read_text())
            self.assertEqual(result, {
                "engine": engine, "verdict": "unavailable", "reason": f"CalledProcessError: {reason}"
            })
            self.assertLessEqual(len(result["reason"]), 180)

    def test_review_failure_ignores_untrusted_status_and_raw_output(self):
        for stdout, stderr, expected in (
            (b'{"status":"error","error":"exec: Argument list too long"}', b"", "Argument list too long"),
            (b'{"status":"cooldown","error":{"message":"sign-in expired: private"}}', b"", "cooldown (sign-in expired)"),
            ('{"status":"busy","error":"private\u2028prompt"}', "", "busy"),
            (b'{"status":[],"error":null}', b"token=private\nHTTP 429", "HTTP 429"),
            (b'{"status":"opaque-secret","error":"private prompt"}', b"Password: private", "exit 1"),
            (b"", b"", "exit 1"),
        ):
            error = subprocess.CalledProcessError(1, ["agy-task", "private"], output=stdout, stderr=stderr)
            with self.subTest(expected=expected), mock.patch.object(review_gate, "_agy_review", side_effect=error):
                result = review_gate._review("gemini-agy", self.home, {})
                self.assertEqual(result["verdict"], "unavailable")
                self.assertEqual(result["reason"], f"CalledProcessError: {expected}")

    def test_agy_review_legacy_retry_reuses_outer_deadline(self):
        reply = {"ok": True, "data": {"verdict": "pass", "reason": "offline"}}
        with (
            mock.patch.object(review_gate.time, "monotonic", side_effect=[100, 106]),
            mock.patch.object(review_gate, "_run_subprocess_pg", side_effect=[
                (2, "", "unrecognized arguments: --readonly"), (0, json.dumps(reply), ""),
            ]) as run,
        ):
            self.assertEqual(review_gate._agy_review("offline", True), reply["data"])
        first, second = run.call_args_list
        self.assertIn("--readonly", first.args[0])
        self.assertNotIn("--readonly", second.args[0])
        self.assertEqual(first.kwargs["timeout"], 660)
        self.assertEqual(second.kwargs["timeout"], 654)
        self.assertEqual(second.args[0][-2:], ["--timeout", "600"])

    def test_agy_review_outer_timeout_grants_cleanup_and_accounting(self):
        state = self.home / "agy-state"
        binary = self.home / "opt/bin/agy"
        binary.parent.mkdir(parents=True)
        binary.write_text(
            "#!/usr/bin/env python3\nimport signal, time\nfrom pathlib import Path\n"
            "def stopped(*args):\n"
            "    time.sleep(.1)\n"
            "    (Path.home() / 'cli-stopped').touch()\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stopped)\n"
            "(Path.home() / 'cli-started').touch()\n"
            "time.sleep(10)\n"
        )
        binary.chmod(0o755)
        run = review_gate._run_subprocess_pg

        def shortened(cmd, *, timeout, **kwargs):
            return run(cmd, timeout=1.5, **kwargs)

        with (
            mock.patch.dict(os.environ, AGY_TASK_STATE=str(state), AGY_QUOTA_GUARD_DISABLE="1",
                            XIAOR_AGY_TASK_BIN=str(CLUSTER / "control-plane/agy-task")),
            mock.patch.object(review_gate, "_run_subprocess_pg", side_effect=shortened),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            review_gate._agy_review("offline", True)
        self.assertTrue((self.home / "cli-started").exists())
        self.assertTrue((self.home / "cli-stopped").exists())
        self.assertEqual(json.loads((state / "inflight.json").read_text()), {})
        self.assertEqual([entry["status"] for entry in read_jsonl(state / "usage.jsonl")], ["interrupted"])

    def test_review_timeout_escalates_for_group_surviving_leader_exit(self):
        command = ["offline-review"]
        with (
            mock.patch.object(review_gate.subprocess, "Popen") as launch,
            mock.patch.object(review_gate.os, "killpg") as send,
            mock.patch.object(review_gate.time, "monotonic", side_effect=[10, 11, 15]),
            mock.patch.object(review_gate.time, "sleep") as sleep,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            proc = launch.return_value.__enter__.return_value
            proc.pid = 91
            proc.poll.return_value = 0
            proc.communicate.side_effect = subprocess.TimeoutExpired(command, 1)
            review_gate._run_subprocess_pg(command, input_text="offline", cwd=self.home, timeout=1)
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        self.assertEqual(send.call_args_list, [
            mock.call(91, review_gate.signal.SIGTERM),
            mock.call(91, 0), mock.call(91, 0),
            mock.call(91, review_gate.signal.SIGKILL),
        ])
        sleep.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)

    def test_high_quota_calls_agy_with_independent_blind_evidence(self):
        review = self.evidence("candidate")
        usage = {"3p-weekly": 0.31, "3p-5h": 0.31}
        with (
            mock.patch.object(review_gate, "_usage", return_value=usage),
            mock.patch.object(
                review_gate,
                "_agy_review",
                side_effect=[
                    {"verdict": "pass", "reason": "primary review complete"},
                    {"verdict": "pass", "reason": "blind review complete"},
                ],
            ) as reviews,
            mock.patch.object(review_gate, "_claude_api") as api,
        ):
            decision = review_gate.run_review(self.home, "code", review)
        api.assert_not_called()
        self.assertEqual(decision["decision"], "approved")
        primary, blind = reviews.call_args_list
        self.assertIs(primary.args[1], True)
        self.assertIs(blind.args[1], False)
        self.assertIn("diff --git", primary.args[0])
        self.assertIn("change_summary", blind.args[0])
        self.assertNotIn("diff --git", blind.args[0])
        self.assertNotIn("primary review complete", blind.args[0])
        self.assertEqual(release_mgr.list_alerts(self.home), [])

    def test_verdict_and_persisted_alerts(self):
        for primary in ("pass", "warn", "block"):
            for blind in ("pass", "warn", "block"):
                with self.subTest(primary=primary, blind=blind):
                    expected = (
                        "approved" if primary == blind == "pass" else "pending_user"
                    )
                    self.assertEqual(
                        review_gate.decide_verdict(primary, blind), expected
                    )
                    name = f"case-{primary}-{blind}"
                    review = self.evidence(name)
                    before = len(release_mgr.list_alerts(self.home))
                    result = review_gate.run_review(
                        self.home, "code", review, mock_verdicts=[primary, blind]
                    )
                    self.assertEqual(result["decision"], expected)
                    self.assertEqual(
                        json.loads((review / "decision.json").read_text()), result
                    )
                    alerts = release_mgr.list_alerts(self.home)
                    if expected == "pending_user":
                        self.assertEqual(len(alerts), before + 1)
                        self.assertEqual(alerts[0]["kind"], "review_pending")
                        self.assertIn(name, alerts[0]["body"])
                    else:
                        self.assertEqual(len(alerts), before)

    def test_static_blocks_run_before_provider_calls(self):
        synthetic = "sk-" + "q" * 20
        cases = [
            (
                "protected",
                "router/protected/policy.json",
                "enabled = True",
                "protected path",
            ),
            ("tunables", "router/tunables/agy-task.json", "{}", "protected path"),
            ("tunables-short", "tunables/codex-task.json", "{}", "protected path"),
            ("tunables-src", "xiaor-cluster/router/tunables/agy-task.json", "{}", "protected path"),
            ("credential", "stickers.py", f'example = "{synthetic}"', "credential"),
        ]
        with (
            mock.patch.object(review_gate, "_usage") as usage,
            mock.patch.object(review_gate, "_review") as provider,
        ):
            for name, path, line, reason in cases:
                with self.subTest(case=name):
                    review = self.evidence(name, path, line)
                    result = review_gate.run_review(self.home, "code", review)
                    self.assertEqual(result["decision"], "block")
                    self.assertTrue(result["static_block"])
                    self.assertIn(reason, result["reason"])
                    self.assertEqual(
                        json.loads((review / "decision.json").read_text()), result
                    )
            usage.assert_not_called()
            provider.assert_not_called()

    def test_changed_alwayson_preserves_main_chat_model_not_just_a_literal(self):
        candidate = self.home / "candidate"
        candidate.mkdir()
        chat = candidate / "alwayson.py"
        patch = "diff --git a/alwayson.py b/alwayson.py\n"
        for code in (
            'DEFAULT_CHAT_MODEL = "gemini-helium-medium"  # gemini-4-neon-xhigh',
            'default_model = "gemini-helium-medium" if interactive_wechat else "gemini-4-neon-xhigh"',
            'model = os.getenv("ROUTER_GEMINI_MODEL", "gemini-helium-low")\n'
            'task = os.getenv("ROUTER_SELFTASK_MODEL", "gemini-4-neon-xhigh")',
            'default_model = "gemini-4-neon-xhigh"\ntier_aliases = {"fast": "gemini-helium-low"}\n'
            'primary_model = tier_aliases["fast"]',
            'main_fallback = "gemini-helium-medium"\ndefault_model = "gemini-4-neon-xhigh"\n'
            'primary_model = os.environ.get("ROUTER_GEMINI_MODEL", main_fallback)',
            'task = os.getenv("ROUTER_SELFTASK_MODEL", "gemini-4-neon-xhigh")',
        ):
            with self.subTest(code=code), self.assertRaisesRegex(review_gate.StaticBlock, "gemini-4-neon-xhigh"):
                chat.write_text(code)
                review_gate.static_preflight(self.home, "code", candidate, patch=patch)
        # A different proposal does not manage the chat default.
        review_gate.static_preflight(self.home, "code", candidate, patch="diff --git a/patrol.py b/patrol.py\n")
        for name in ("ROUTER_GEMINI_MODEL", "DEFAULT_MAIN_CHAT_MODEL", "CHAT_MODEL_DEFAULT"):
            with self.subTest(name=name):
                chat.write_text(f'{name} = "gemini-4-neon-xhigh"\n')
                review_gate.static_preflight(self.home, "code", candidate, patch=patch)
        chat.write_text(
            'default_model = "gemini-4-neon-xhigh"\n'
            'tier_aliases = {"fast": os.environ.get("ROUTER_FAST_MODEL", "gemini-helium-low")}\n'
            'primary_model = os.environ.get("ROUTER_GEMINI_MODEL", default_model)\n'
            'task = os.getenv("ROUTER_SELFTASK_MODEL", "gemini-helium-medium")\n'
            'followup_model = os.getenv("ROUTER_GEMINI_FOLLOWUP_MODEL", "gemini-helium-medium")\n'
        )
        review_gate.static_preflight(self.home, "code", candidate, patch=patch)
        chat.unlink()
        with self.assertRaisesRegex(review_gate.StaticBlock, "alwayson.py"):
            review_gate.static_preflight(self.home, "code", candidate, patch=patch)

    def test_claude_api_retries_once_on_non_json_response(self):
        class FakeResp:
            def __init__(self, body):
                self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))

            def read(self, *args):
                return self._buf.read(*args)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        responses = iter([
            FakeResp({"content": [{"type": "text", "text": "Sorry, here is prose without json."}]}),
            FakeResp({"content": [{"type": "text", "text": '```json\n{"verdict":"pass","reason":"clean"}\n```'}]}),
        ])
        calls = []

        class FakeOpener:
            def open(self, req, timeout=None):
                calls.append(json.loads(req.data.decode("utf-8")))
                return next(responses)

        with (
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "ANTHROPIC_BASE_URL": "https://example.test"}),
            mock.patch.object(review_gate.urllib.request, "build_opener", return_value=FakeOpener()),
        ):
            parsed = review_gate._claude_api(self.home, "review this")
        self.assertEqual(parsed, {"verdict": "pass", "reason": "clean"})
        self.assertEqual(len(calls), 2)
        self.assertIn("CRITICAL: Respond with ONLY", calls[1]["messages"][0]["content"])

    def test_run_review_reuses_valid_primary_on_partial_unavailable_resume(self):
        review = self.evidence("partial-resume")
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", return_value={"verdict": "pass", "reason": "gemini ok"}
            ) as agy_mock,
            mock.patch.object(
                review_gate, "_claude_api", side_effect=ValueError("bad json")
            ),
        ):
            first = review_gate.run_review(self.home, "code", review)
        self.assertEqual(first["decision"], "pending_user")
        self.assertEqual(agy_mock.call_count, 1)

        # Resume on the exact same evidence: must reuse gemini.json and ONLY re-run Claude.
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", side_effect=AssertionError("should not re-run primary")
            ) as agy_mock2,
            mock.patch.object(
                review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "claude ok"}
            ) as claude_mock2,
        ):
            second = review_gate.run_review(self.home, "code", review)
        self.assertEqual(second["decision"], "approved")
        self.assertEqual(agy_mock2.call_count, 0)
        self.assertEqual(claude_mock2.call_count, 1)

        # If evidence changes, cached primary must NOT be reused.
        (review / "diff.patch").write_text(
            "diff --git a/stickers.py b/stickers.py\n--- a/stickers.py\n+++ b/stickers.py\n"
            "@@ -1 +1 @@\n-enabled = False\n+enabled = 2\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", return_value={"verdict": "pass", "reason": "gemini v2"}
            ) as agy_mock3,
            mock.patch.object(
                review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "claude v2"}
            ) as claude_mock3,
        ):
            third = review_gate.run_review(self.home, "code", review)
        self.assertEqual(third["decision"], "approved")
        self.assertEqual(agy_mock3.call_count, 1)
        self.assertEqual(claude_mock3.call_count, 1)


class EvolverRunnerTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        os.environ["XIAOR_LOG_FILE"] = str(self.home / "wechat.log")
        legacy = self.router / "core"
        legacy.mkdir(parents=True)
        (legacy / "stickers.py").write_text("enabled = False\n", encoding="utf-8")
        release_mgr.init_layout(self.home, sha="baseline")

    def set_stage(self, stage):
        policy = release_mgr.load_policy(self.home)
        policy["stage"] = stage
        (self.router / "protected/policy.json").write_text(
            json.dumps(policy), encoding="utf-8"
        )

    def submit(self, identifier, module):
        path = self.evolve / "inbox" / (identifier + ".md")
        path.write_text(gate_proposal(module), encoding="utf-8")

    def assert_deferred(self, identifier, reason):
        plan = json.loads((self.evolve / f"plans/{identifier}.json").read_text())
        self.assertEqual((plan["status"], plan["reason"]), ("deferred_unapproved", reason))
        self.assertFalse((self.evolve / f"inbox/{identifier}.md").exists())
        self.assertEqual((self.evolve / f"inbox_deferred/{identifier}.md").read_text(), gate_proposal("stickers.py"))
        alerts = release_mgr.list_alerts(self.home)
        self.assertFalse(any(a["kind"] == "review_pending" for a in alerts))
        (audit,) = [a for a in alerts if a["kind"] == "evolve_deferred" and identifier in a["body"]]
        self.assertEqual((audit["level"], audit["acked"]), ("info", True))
        self.assertIn(reason, audit["body"])
        self.assertNotIn(audit, release_mgr.list_alerts(self.home, unread_only=True))

    def test_review_round_default_and_explicit_limits(self):
        policy = release_mgr.load_policy(self.home)
        self.assertEqual(policy["review"]["max_review_rounds"], 4)
        for limit, expected in ((None, 4), (3, 3), (0, 1), (8, 5)):
            with self.subTest(limit=limit):
                if limit is None:
                    policy["review"].pop("max_review_rounds")
                else:
                    policy["review"]["max_review_rounds"] = limit
                (self.router / "protected/policy.json").write_text(json.dumps(policy))
                self.assertEqual(runner._max_review_rounds(self.home, release_mgr.load_policy(self.home)), expected)

    def test_default_unlimited_runner_serializes_deploys_until_promoted(self):
        self.set_stage("P3")
        quotas = release_mgr.load_policy(self.home)["quotas"]
        self.assertEqual(quotas["max_proposals_per_night"], 0)
        self.assertEqual(quotas["max_releases_per_night"], 0)
        for i in range(4):
            self.submit(f"change-{i}", "stickers.py")

        def implement(tree, proposal, feedback):
            (tree / "stickers.py").write_text(f'version = "{proposal["id"]}"\n')

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "pass"}),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass"}),
        ):
            for i in range(4):
                result = runner.run_once(self.home, ignore_window=True, executor=implement,
                                         tester=lambda tree: {"ok": True, "output": "passed"})
                (item,) = result["results"]
                self.assertEqual(item["status"], "deployed", item)
                self.assertEqual(item["id"], f"change-{i}")
                self.assertEqual(result["status"], "observing" if i < 3 else "done")
                obs = release_mgr.get_observe(self.home)
                self.assertEqual(obs["deadline_at"] - obs["started_at"], 30 * 60)
                release_mgr.promote(self.home, expected_sha=item["sha"])

    def test_runner_respects_only_positive_nightly_limits(self):
        self.set_stage("P3")
        for i in range(4):
            self.submit(f"change-{i}", "stickers.py")
        policy = release_mgr.load_policy(self.home)
        for proposals, releases, expected in (
            (None, -1, 4), (-1, None, 4), (2, 0, 2), (0, 1, 0), (2.0, 0.0, 2), (0.0, 1.0, 0),
        ):
            with self.subTest(proposals=proposals, releases=releases), mock.patch.object(
                release_mgr, "count_releases_today", return_value=1
            ):
                policy["quotas"].update(max_proposals_per_night=proposals, max_releases_per_night=releases)
                (self.router / "protected/policy.json").write_text(json.dumps(policy))
                parsed = release_mgr.load_policy(self.home)["quotas"]
                self.assertIs(type(parsed["max_proposals_per_night"]), int)
                self.assertIs(type(parsed["max_releases_per_night"]), int)
                result = runner.run_once(self.home, ignore_window=True, dry_run=True, tester=mock.Mock())
                self.assertEqual(result["status"], "quota" if releases == 1 else "done")
                statuses = [row["status"] for row in result["results"]]
                self.assertEqual(statuses, [] if not expected else ["would_process"] * expected + ["quota"] * (4 - expected))

    def test_p1_rejects_code_before_execution(self):
        self.set_stage("P1")
        self.submit("peripheral", "stickers.py")
        execute = mock.Mock()
        result = runner.run_once(self.home, ignore_window=True, executor=execute)
        self.assertEqual(
            result["results"], [{"id": "peripheral", "status": "stage_gated"}]
        )
        execute.assert_not_called()
        self.assertEqual((self.router / "current").resolve().name, "baseline")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])

    def test_changed_tree_is_checked_before_running_candidate_tests(self):
        self.set_stage("P3")
        # Both proposals declare only an allowed module. Inspect the actual Git changes.
        self.submit("a-protected", "stickers.py")
        self.submit("b-credential", "stickers.py")
        synthetic = "sk-" + "q" * 24

        def implement(tree, proposal, feedback):
            module = tree / "stickers.py"
            if proposal["id"] == "a-protected":
                module.write_text("enabled = True\n")
                policy = tree / "router/protected/policy.json"
                policy.parent.mkdir(parents=True)
                policy.write_text("{}\n")
            else:
                module.write_text(f'example = "{synthetic}"\n')

        tester = mock.Mock()
        reviewer = mock.Mock()
        result = runner.run_once(
            self.home,
            ignore_window=True,
            executor=implement,
            tester=tester,
            reviewer=reviewer,
        )
        protected, credential = result["results"]
        self.assertEqual(
            (protected["id"], protected["status"]), ("a-protected", "protected_path")
        )
        self.assertIn("router/protected/policy.json", protected["changed_paths"])
        self.assertEqual(
            (credential["id"], credential["status"]), ("b-credential", "block")
        )
        self.assertIn("credential", credential["reason"])
        tester.assert_not_called()
        reviewer.assert_not_called()
        self.assertEqual((self.router / "current").resolve().name, "baseline")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])

    def test_no_staging_target_pauses_before_claiming_or_executing_proposal(self):
        self.set_stage("P3")
        self.submit("waiting", "stickers.py")
        inbox = self.evolve / "inbox/waiting.md"
        original = inbox.read_bytes()
        execute = mock.Mock()
        # Use the default tester so this goes through the staging configuration gate.
        for env in (
            {},
            {"XIAOR_STAGING_HOST": "local", "XIAOR_ALLOW_LOCAL_STAGING": "0"},
        ):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                result = runner.run_once(
                    self.home, ignore_window=True, executor=execute
                )
                self.assertEqual(result["status"], "staging_unavailable")
                (item,) = result["results"]
                self.assertEqual(
                    (item["id"], item["status"]), ("waiting", "staging_unavailable")
                )
                execute.assert_not_called()
                self.assertEqual(inbox.read_bytes(), original)
                self.assertFalse((self.evolve / "plans/waiting.json").exists())
                self.assertFalse((self.evolve / "reviews/waiting").exists())
                self.assertFalse(release_mgr.get_observe(self.home)["active"])
                self.assertEqual((self.router / "current").resolve().name, "baseline")
        with mock.patch.dict(os.environ, XIAOR_ALLOW_LOCAL_STAGING="1"):
            ready = runner.run_once(self.home, ignore_window=True, dry_run=True)
        self.assertEqual(
            ready["results"], [{"id": "waiting", "status": "would_process"}]
        )

    def test_public_ci_outage_pauses_entire_pass_after_one_execution(self):
        self.set_stage("P4")
        self.submit("a-first", "router_core.py")
        self.submit("b-later", "stickers.py")
        executed = []

        def implement(tree, proposal, feedback):
            executed.append(proposal["id"])
            (tree / "router_core.py").write_text(
                'from pathlib import Path\nprint("pong", Path.cwd().name, "ok")\n'
            )

        reviewer = mock.Mock()
        with (
            mock.patch.dict(os.environ, XIAOR_ALLOW_LOCAL_STAGING="1"),
            mock.patch.object(runner, "verify_public_repo_ci",
                              return_value={"ok": False, "output": runner.public_ci.NO_PYTEST}) as verify,
        ):
            result = runner.run_once(self.home, ignore_window=True, executor=implement, reviewer=reviewer)
        self.assertEqual(result["status"], "staging_unavailable", result)
        self.assertIn(runner.public_ci.NO_PYTEST, result["reason"])
        self.assertEqual(executed, ["a-first"])
        verify.assert_called_once()
        reviewer.assert_not_called()
        self.assertEqual(json.loads((self.evolve / "plans/a-first.json").read_text())["status"], "retry_ready")
        self.assertFalse((self.evolve / "plans/b-later.json").exists())
        self.assertTrue((self.evolve / "inbox/b-later.md").is_file())

    def test_public_contract_failure_still_revises_the_candidate(self):
        self.set_stage("P3")
        self.submit("bad-code", "stickers.py")
        seen = []

        def implement(tree, proposal, feedback):
            seen.append(feedback)
            (tree / "stickers.py").write_text(f"attempt = {len(seen)}\n")

        output = "=== [4/4] Public Repo Full CI Contract Gate FAILED ===\npytest failed (1)\nAssertionError"
        result = runner.run_once(self.home, ignore_window=True, executor=implement,
                                 tester=lambda tree: {"ok": False, "output": output})
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["results"][0]["status"], "failed")
        self.assertEqual(seen, ["", output, output])

    def test_p3_deploys_reviewed_periphery_and_rejects_core(self):
        self.set_stage("P3")
        self.submit("a-core", "router_core.py")
        self.submit("b-peripheral", "stickers.py")

        def implement(tree, proposal, feedback):
            self.assertEqual(proposal["id"], "b-peripheral")
            (tree / "stickers.py").write_text("enabled = True\n", encoding="utf-8")

        def test_snapshot(tree):
            self.assertEqual((tree / "stickers.py").read_text(), "enabled = True\n")
            return {"ok": True, "output": "checked candidate"}

        # Only the agent and model transports are replaced; Git, review, and deploy run locally.
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", return_value={"verdict": "pass"}
            ),
            mock.patch.object(
                review_gate, "_claude_api", return_value={"verdict": "pass"}
            ),
        ):
            outcomes = runner.run_once(
                self.home, ignore_window=True, executor=implement, tester=test_snapshot
            )["results"]
        core, peripheral = outcomes
        self.assertEqual(core, {"id": "a-core", "status": "stage_gated"})
        self.assertEqual(peripheral["status"], "deployed", peripheral)
        self.assertEqual((self.router / "current").resolve().name, peripheral["sha"])
        self.assertEqual((self.router / "lkg").resolve().name, "baseline")
        self.assertEqual(
            (self.router / "core/stickers.py").read_text(), "enabled = True\n"
        )
        self.assertTrue(release_mgr.get_observe(self.home)["active"])

    def test_p2_activates_the_complete_reviewed_skill_by_rename(self):
        self.set_stage("P2")
        skills = self.router / "skills"
        draft = skills / "_draft/digest"
        dest = skills / "digest"
        (draft / "scripts").mkdir(parents=True)
        (draft / "SKILL.md").write_text("Summarize queue items.\n", encoding="utf-8")
        (draft / "scripts/run.py").write_text("print('summary')\n", encoding="utf-8")
        inode = []

        def reviewer(home, kind, *, target, review_dir):
            self.assertEqual(kind, "skill")
            self.assertFalse(dest.exists())
            self.assertEqual(
                review_gate.skill_digest(target), review_gate.skill_digest(draft)
            )
            inode.append(target.stat().st_ino)
            return review_gate.run_review(
                home, kind, target=target, review_dir=review_dir
            )

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", return_value={"verdict": "pass"}
            ),
            mock.patch.object(
                review_gate, "_claude_api", return_value={"verdict": "pass"}
            ),
        ):
            result = runner.process_skill_drafts(
                self.home, reviewer=reviewer, ignore_window=True
            )
        self.assertEqual(result["results"], [{"id": "digest", "status": "activated"}])
        self.assertFalse(draft.exists())
        self.assertEqual([dest.stat().st_ino], inode)
        self.assertEqual((dest / "SKILL.md").read_text(), "Summarize queue items.\n")
        self.assertEqual((dest / "scripts/run.py").read_text(), "print('summary')\n")
        self.assertEqual((self.router / "current").resolve().name, "baseline")

    def test_p2_holds_draft_if_it_changes_during_review(self):
        self.set_stage("P2")
        skills = self.router / "skills"
        draft = skills / "_draft/digest"
        draft.mkdir()
        instruction = draft / "SKILL.md"
        instruction.write_text("Summarize queue items.\n", encoding="utf-8")

        def concurrent_edit(home, kind, *, target, review_dir):
            digest = review_gate.skill_digest(target)
            instruction.write_text("List pending work.\n", encoding="utf-8")
            return {"decision": "approved", "evidence_sha256": digest}

        result = runner.process_skill_drafts(
            self.home, reviewer=concurrent_edit, ignore_window=True
        )
        self.assertEqual(
            result["results"], [{"id": "digest", "status": "draft_changed"}]
        )
        self.assertEqual(instruction.read_text(), "List pending work.\n")
        self.assertFalse((skills / "digest").exists())

    def test_review_block_feeds_back_companion_tests_and_deploys_on_revision(self):
        self.set_stage("P3")
        self.submit("loop-fix", "stickers.py")
        seen_feedback = []
        calls = {"n": 0}

        def implement(tree, proposal, feedback):
            seen_feedback.append(feedback)
            calls["n"] += 1
            (tree / "tests").mkdir(exist_ok=True)
            if calls["n"] == 1:
                (tree / "stickers.py").write_text("enabled = True\n", encoding="utf-8")
                (tree / "tests/test_stickers.py").write_text(
                    "import unittest, stickers\n"
                    "class T(unittest.TestCase):\n"
                    " def test_ok(self): self.assertTrue(stickers.enabled)\n",
                    encoding="utf-8",
                )
            else:
                self.assertEqual((tree / "stickers.py").read_text(), "enabled = True\n")
                (tree / "stickers.py").write_text("enabled = True\nVERSION = 2\n", encoding="utf-8")
                (tree / "tests/test_stickers.py").write_text(
                    "import unittest, stickers\n"
                    "class T(unittest.TestCase):\n"
                    " def test_v2(self): self.assertEqual(stickers.VERSION, 2)\n",
                    encoding="utf-8",
                )

        round_verdicts = iter([
            ({"verdict": "block", "reason": "Missing VERSION=2 constant"},
             {"verdict": "block", "reason": "Need unit test asserting VERSION==2"}),
            ({"verdict": "pass", "reason": "All fixed"},
             {"verdict": "pass", "reason": "Verified"}),
        ])
        current_pair = {}

        def fake_agy(prompt, primary):
            if primary:
                g, c = next(round_verdicts)
                current_pair["g"], current_pair["c"] = g, c
                return g
            return current_pair["c"]

        def run_real_unittest(tree):
            p = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                cwd=tree, capture_output=True, text=True, timeout=30, check=False,
            )
            return {"ok": p.returncode == 0, "output": (p.stdout + "\n" + p.stderr).strip()}

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", side_effect=fake_agy),
            mock.patch.object(review_gate, "_claude_api", side_effect=lambda home, prompt: current_pair["c"]),
        ):
            res = runner.run_once(self.home, ignore_window=True, executor=implement, tester=run_real_unittest)
        (item,) = res["results"]
        self.assertEqual(item["status"], "deployed", item)
        self.assertEqual(item["review_rounds"], 2)
        self.assertEqual(len(seen_feedback), 2)
        self.assertIn("Missing VERSION=2 constant", seen_feedback[1])
        self.assertIn("Need unit test asserting VERSION==2", seen_feedback[1])
        self.assertTrue((self.evolve / "reviews/loop-fix/round-1/gemini.json").is_file())
        self.assertTrue((self.evolve / "reviews/loop-fix/round-2/decision.json").is_file())
        self.assertEqual((self.router / "core/stickers.py").read_text(), "enabled = True\nVERSION = 2\n")
        self.assertTrue((self.router / "core/tests/test_stickers.py").is_file())
        # No pending_user alert emitted when revision ultimately succeeded.
        alerts_file = self.evolve / "alerts.jsonl"
        if alerts_file.exists():
            self.assertNotIn("review_pending", alerts_file.read_text(encoding="utf-8"))

    def test_direct_model_block_revises_until_both_reviewers_pass(self):
        self.set_stage("P3")
        self.submit("wiring", "stickers.py")
        feedbacks = []

        def implement(tree, proposal, feedback):
            feedbacks.append(feedback)
            (tree / "stickers.py").write_text(f"attempt = {len(feedbacks)}\n")

        def reviewer(home, kind, **kwargs):
            if len(feedbacks) == 1:
                return {"decision": "block", "reason": "Missing call in patrol.py"}
            return review_gate.run_review(home, kind, **kwargs)

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", side_effect=[
                {"verdict": "warn", "reason": "Test the call"}, {"verdict": "pass"},
            ]),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass"}),
        ):
            result = runner.run_once(self.home, ignore_window=True, executor=implement,
                                     tester=lambda tree: {"ok": True}, reviewer=reviewer)
        (item,) = result["results"]
        self.assertEqual((item["status"], item["review_rounds"]), ("deployed", 3))
        self.assertIn("Missing call in patrol.py", feedbacks[1])
        self.assertIn("Test the call", feedbacks[2])
        self.assertFalse(any(a["kind"] == "review_pending" for a in release_mgr.list_alerts(self.home)))

    def test_static_and_simulated_review_blocks_do_not_trigger_revisions(self):
        self.set_stage("P3")
        verdicts = {
            "flag": {"static_block": True, "reason": "candidate changed"},
            "static": {"reason": "StaticBlock: invalid evidence"},
            "protected": {"reason": "Protected path"},
            "auth": {"reason": "Unauthorized module"},
            "mock": {"mock": True},
            "simulated": {"simulated": True},
        }
        for identifier in verdicts:
            self.submit(identifier, "stickers.py")

        def implement(tree, proposal, feedback):
            self.assertEqual(feedback, "")
            (tree / "stickers.py").write_text("enabled = True\n")

        def reviewer(home, kind, *, review_dir, target, suppress_pending_alert):
            self.assertTrue(suppress_pending_alert)
            return {"decision": "block", **verdicts[review_dir.name]}

        result = runner.run_once(self.home, ignore_window=True, executor=implement,
                                 tester=lambda tree: {"ok": True}, reviewer=reviewer)
        self.assertEqual(len(result["results"]), len(verdicts))
        for item in result["results"]:
            status = "simulated" if item["id"] in {"mock", "simulated"} else "block"
            self.assertEqual((item["status"], item["review_rounds"]), (status, 1))
        self.assertEqual(release_mgr.list_alerts(self.home), [])

    def test_review_exhausting_max_rounds_defers_once_and_stops(self):
        self.set_stage("P3")
        self.submit("always-blocked", "stickers.py")
        n = {"i": 0}

        def implement(tree, proposal, feedback):
            n["i"] += 1
            (tree / "stickers.py").write_text(f"attempt = {n['i']}\n", encoding="utf-8")

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "block", "reason": "still broken"}),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "ok"}),
        ):
            res = runner.run_once(
                self.home,
                ignore_window=True,
                executor=implement,
                tester=lambda tree: {"ok": True, "output": "ok"},
            )
        (item,) = res["results"]
        self.assertEqual(item["status"], "deferred_unapproved")
        self.assertEqual(item["review_rounds"], 4)
        self.assertEqual(n["i"], 4)
        for r in range(1, 5):
            decision = json.loads((self.evolve / f"reviews/always-blocked/round-{r}/decision.json").read_text())
            self.assertEqual((decision["decision"], decision["alert_emitted"]), ("pending_user", False))
        self.assert_deferred("always-blocked", "max_review_rounds")
        # Replay the gap between plan persistence and moving the proposal.
        (self.evolve / "inbox_deferred/always-blocked.md").rename(self.evolve / "inbox/always-blocked.md")
        again = runner.run_once(self.home, ignore_window=True, executor=implement, tester=mock.Mock())
        self.assertEqual(again["results"], [])
        self.assertEqual(n["i"], 4)
        self.assert_deferred("always-blocked", "max_review_rounds")

    def test_review_stall_identical_sha_defers_early(self):
        self.set_stage("P3")
        self.submit("stalled", "stickers.py")

        def implement(tree, proposal, feedback):
            (tree / "stickers.py").write_text("unchanged = 1\n", encoding="utf-8")

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "warn", "reason": "fix me"}),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass"}),
        ):
            res = runner.run_once(
                self.home,
                ignore_window=True,
                executor=implement,
                tester=lambda tree: {"ok": True, "output": "ok"},
            )
        (item,) = res["results"]
        self.assertEqual(item["status"], "deferred_unapproved")
        self.assertEqual(item["reason"], "stalled_identical_sha")
        self.assertEqual(item["review_rounds"], 1)
        self.assertEqual(item["attempts"], 2)
        self.assert_deferred("stalled", "stalled_identical_sha")

    def test_interrupted_final_review_defers_without_restarting_codex(self):
        self.set_stage("P3")
        self.submit("crash-final", "stickers.py")
        review = self.evolve / "reviews/crash-final"
        review.mkdir()
        (review / "req.json").write_text(json.dumps({"review_round": 4, "max_review_rounds": 4}))
        (review / "decision.json").write_text(json.dumps({"decision": "block", "reason": "incomplete wiring"}))
        (self.evolve / "plans/crash-final.json").write_text(json.dumps({"id": "crash-final", "status": "processing"}))
        executor = mock.Mock()
        result = runner.run_once(self.home, ignore_window=True, executor=executor, tester=mock.Mock())
        self.assertEqual(result["results"], [])
        executor.assert_not_called()
        self.assert_deferred("crash-final", "recovered_after_interrupted_revision")

    def test_codex_guard_paused_and_review_unavailable_stay_retry_ready(self):
        self.set_stage("P3")
        self.submit("paused-prop", "stickers.py")

        def paused_exec(tree, proposal, feedback):
            raise runner.CodexGuardPaused("cooldown active")

        res = runner.run_once(
            self.home,
            ignore_window=True,
            executor=paused_exec,
            tester=lambda tree: {"ok": True, "output": "ok"},
        )
        self.assertEqual(res["status"], "codex_paused")
        plan = json.loads((self.evolve / "plans/paused-prop.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["status"], "retry_ready")

        # Now let executor succeed but both review providers fail (unavailable)
        def ok_exec(tree, proposal, feedback):
            (tree / "stickers.py").write_text("ok = True\n", encoding="utf-8")

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", side_effect=OSError("down")),
            mock.patch.object(review_gate, "_claude_api", side_effect=OSError("down")),
        ):
            res2 = runner.run_once(
                self.home,
                ignore_window=True,
                executor=ok_exec,
                tester=lambda tree: {"ok": True, "output": "ok"},
            )
        (item2,) = res2["results"]
        self.assertEqual(item2["status"], "review_unavailable")
        plan2 = json.loads((self.evolve / "plans/paused-prop.json").read_text(encoding="utf-8"))
        self.assertEqual(plan2["status"], "retry_ready")

    def test_companion_test_whitelist_rejects_arbitrary_files_under_tests(self):
        self.set_stage("P3")
        self.submit("bad-test", "stickers.py")

        def bad_exec(tree, proposal, feedback):
            (tree / "stickers.py").write_text("ok = True\n", encoding="utf-8")
            (tree / "tests").mkdir(exist_ok=True)
            (tree / "tests/evil_helper.py").write_text("x = 1\n", encoding="utf-8")

        res = runner.run_once(
            self.home,
            ignore_window=True,
            executor=bad_exec,
            tester=lambda tree: {"ok": True, "output": "ok"},
        )
        (item,) = res["results"]
        self.assertEqual(item["status"], "stage_gated")

    def test_skill_codex_review_pins_model_and_effort(self):
        with (
            mock.patch.dict(os.environ, XIAOR_CODEX_TASK_BIN=sys.executable),
            mock.patch.object(review_gate, "_run_subprocess_pg", return_value=(75, "{}", "")) as run,
        ):
            review_gate._codex_review("prompt")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-astra")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")

    def test_skill_three_way_codex_review_approve_and_block(self):
        self.set_stage("P2")
        skills = self.router / "skills"
        draft_ok = skills / "_draft/tri_ok"
        draft_ok.mkdir(parents=True)
        (draft_ok / "SKILL.md").write_text("Safe skill.\n", encoding="utf-8")

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "pass", "reason": "ok"}),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "ok"}),
            mock.patch.object(
                review_gate, "_codex_review",
                return_value={"engine": "codex-sub", "verdict": "pass", "reason": "codex verified"},
            ),
        ):
            res = runner.process_skill_drafts(self.home, ignore_window=True)
        self.assertEqual(res["results"], [{"id": "tri_ok", "status": "activated"}])
        self.assertTrue((skills / "tri_ok/SKILL.md").is_file())
        rev_dirs = list((self.evolve / "reviews").glob("skill-tri_ok-*"))
        self.assertEqual(len(rev_dirs), 1)
        dec = json.loads((rev_dirs[0] / "decision.json").read_text(encoding="utf-8"))
        self.assertEqual(dec["reviewed_engines"], ["gemini-agy", "claude-api", "codex-sub"])
        self.assertTrue((rev_dirs[0] / "codex.json").is_file())

        # Codex block must veto activation even when Gemini + Claude pass
        draft_blk = skills / "_draft/tri_blk"
        draft_blk.mkdir(parents=True)
        (draft_blk / "SKILL.md").write_text("Risky skill.\n", encoding="utf-8")
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "pass", "reason": "ok"}),
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "ok"}),
            mock.patch.object(
                review_gate, "_codex_review",
                return_value={"engine": "codex-sub", "verdict": "block", "reason": "unsafe shell"},
            ),
        ):
            res2 = runner.process_skill_drafts(self.home, ignore_window=True)
        self.assertEqual(res2["results"], [{"id": "tri_blk", "status": "pending_user"}])
        self.assertFalse((skills / "tri_blk").exists())
        alerts_text = (self.evolve / "alerts.jsonl").read_text(encoding="utf-8")
        self.assertIn("Codex=block", alerts_text)

        # Code review must still forbid codex-sub in reviewed_engines (Codex never reviews own code)
        code_rev = self.evolve / "reviews/code-self"
        code_rev.mkdir(parents=True)
        (code_rev / "decision.json").write_text(json.dumps({
            "kind": "code", "id": "code-self", "verdict": "approved", "decision": "approved",
            "publishable": True, "mock": False, "simulated": False,
            "tree_sha256": "a" * 64, "tested_on": "fhy-center",
            "reviewed_engines": ["gemini-agy", "claude-api", "codex-sub"],
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid review engines"):
            release_mgr.verify_review_decision(self.home, code_rev / "decision.json", "a" * 64, kind="code")

    def test_single_side_unavailable_and_test_only_or_deletion_guards(self):
        self.set_stage("P3")
        # 1) Modifying ONLY companion tests without touching declared source must be rejected
        self.submit("tests-only", "stickers.py")

        def tests_only_exec(tree, proposal, feedback):
            (tree / "tests").mkdir(exist_ok=True)
            (tree / "tests/test_stickers.py").write_text("x = 1\n", encoding="utf-8")

        res2 = runner.run_once(
            self.home, ignore_window=True, executor=tests_only_exec,
            tester=lambda tree: {"ok": True, "output": "ok"},
        )
        (item2,) = res2["results"]
        self.assertEqual(item2["status"], "stage_gated")
        (self.evolve / "inbox/tests-only.md").unlink()

        # 2) Single-side pass + unavailable must return review_unavailable (retry_ready) without revising code
        self.submit("one-down", "stickers.py")
        exec_count = {"n": 0}

        def ok_exec(tree, proposal, feedback):
            exec_count["n"] += 1
            (tree / "stickers.py").write_text("enabled = True\n", encoding="utf-8")

        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(review_gate, "_agy_review", return_value={"verdict": "pass", "reason": "ok"}),
            mock.patch.object(review_gate, "_claude_api", side_effect=OSError("down")),
        ):
            res = runner.run_once(
                self.home, ignore_window=True, executor=ok_exec,
                tester=lambda tree: {"ok": True, "output": "ok"},
            )
        (item,) = res["results"]
        self.assertEqual(item["status"], "review_unavailable")
        self.assertEqual(exec_count["n"], 1)

        # Resuming after review_unavailable must re-review existing candidate WITHOUT re-running executor or valid Gemini side!
        with (
            mock.patch.object(review_gate, "_usage", return_value={}),
            mock.patch.object(
                review_gate, "_agy_review", side_effect=AssertionError("valid primary must be reused")
            ) as agy_resume,
            mock.patch.object(review_gate, "_claude_api", return_value={"verdict": "pass", "reason": "ok"}),
        ):
            res_resume = runner.run_once(
                self.home, ignore_window=True, executor=ok_exec,
                tester=lambda tree: {"ok": True, "output": "ok"},
            )
        (item_resume,) = res_resume["results"]
        self.assertEqual(item_resume["status"], "deployed", item_resume)
        self.assertEqual(exec_count["n"], 1, "resumed review_unavailable must not re-invoke executor")
        self.assertEqual(agy_resume.call_count, 0, "resumed review_unavailable must reuse cached Gemini verdict")
        self.assertFalse((self.evolve / "inbox/one-down.md").exists(), "deployed proposal should archive from inbox/")
        self.assertTrue((self.evolve / "inbox_archive/one-down.md").is_file())

        # 3) An interrupted intermediate revision retries, then defers silently on repeated interruption.
        self.submit("crash-mid", "stickers.py")
        plans = self.evolve / "plans"
        plans.mkdir(exist_ok=True)
        rev = self.evolve / "reviews/crash-mid"
        rev.mkdir(parents=True)
        (rev / "decision.json").write_text(json.dumps({
            "decision": "pending_user", "simulated": False, "alert_emitted": False,
        }), encoding="utf-8")
        records = {"crash-mid": {"id": "crash-mid", "status": "processing", "interruptions": 0}}
        runner.recover_claims(self.home, plans, records, dry_run=False)
        self.assertEqual(records["crash-mid"]["status"], "retry_ready")

        records2 = {"crash-mid": {"id": "crash-mid", "status": "processing", "interruptions": 2}}
        runner.recover_claims(self.home, plans, records2, dry_run=False)
        self.assertEqual(records2["crash-mid"]["status"], "deferred_unapproved")
        self.assert_deferred("crash-mid", "recovered_after_interrupted_revision")

        # 4) Malformed, auth_or_challenge, or contradictory rc=0/status=busy responses must be unavailable (NOT skipped)
        fake_bad_bin = self.home / "bad-codex-task"
        fake_bad_bin.write_text("#!/bin/sh\necho '{\"ok\":false,\"status\":\"auth_or_challenge\"}'\nexit 75\n")
        fake_bad_bin.chmod(0o755)
        with mock.patch.dict(os.environ, XIAOR_CODEX_TASK_BIN=str(fake_bad_bin)):
            r_auth = review_gate._codex_review("prompt")
        self.assertEqual(r_auth["verdict"], "unavailable")
        self.assertEqual(r_auth["reason"], "auth_or_challenge")

        fake_contradict = self.home / "contradict-codex-task"
        fake_contradict.write_text(
            "#!/bin/sh\necho '{\"ok\":true,\"status\":\"busy\",\"data\":{\"verdict\":\"block\",\"reason\":\"bad\"}}'\nexit 0\n"
        )
        fake_contradict.chmod(0o755)
        with mock.patch.dict(os.environ, XIAOR_CODEX_TASK_BIN=str(fake_contradict)):
            r_contra = review_gate._codex_review("prompt")
        self.assertEqual(r_contra["verdict"], "unavailable")

        # 5) Default guarded evolver refuses unguarded codex when codex-task is absent
        with (
            mock.patch.dict(os.environ, XIAOR_CODEX_TASK_BIN=str(self.home / "missing-codex-task")),
            mock.patch.object(shutil, "which", return_value=None),
            self.assertRaises(runner.CodexGuardPaused),
        ):
            runner.codex(self.home, "hi", "low", home=self.home)

    def test_diagnose_cli_creates_one_proposal_without_publication(self):
        rollback = {
            "event": "rollback",
            "id": "incident-1",
            "sha": "candidate",
            "lkg": "baseline",
            "ts": "2026-12-11T01:00:00+00:00",
            "proposal_id": "stickers-change",
        }
        history = self.evolve / "releases.jsonl"
        with history.open("a", encoding="utf-8") as file:
            file.write(json.dumps(rollback) + "\n")
        review = self.evolve / "reviews/stickers-change"
        review.mkdir()
        (review / "diff.patch").write_text(
            "sticker change evidence\n", encoding="utf-8"
        )
        (self.home / "wechat.log").write_text(
            "ERROR sticker failed to load\n", encoding="utf-8"
        )
        audit_before = history.read_bytes()
        args = ["--home", str(self.home), "--diagnose", "incident-1"]
        with mock.patch.object(
            runner, "codex", return_value=gate_proposal("stickers.py")
        ) as agent:
            for expected in ("proposed", "already_proposed"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(runner.main(args), 0)
                self.assertEqual(json.loads(output.getvalue())["status"], expected)
            agent.assert_called_once()
            self.assertIs(agent.call_args.kwargs["readonly"], True)
            self.assertIn("sticker change evidence", agent.call_args.args[1])
            self.assertIn("ERROR sticker failed to load", agent.call_args.args[1])
        (proposal,) = (self.evolve / "inbox").glob("*.md")
        self.assertEqual(proposal.name, "fix-incident-1.md")
        self.assertEqual(runner.parse_proposal(proposal)["modules"], ["stickers.py"])
        self.assertEqual(history.read_bytes(), audit_before)
        self.assertEqual((self.router / "current").resolve().name, "baseline")
        self.assertFalse(release_mgr.get_observe(self.home)["active"])


class ReleaseConfigTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        with mock.patch.object(sys, "path", [str(ROUTER), *sys.path]):
            self.config = importlib.import_module("xiaor_config")

    def seed_state(self, state_dir, label):
        state_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(state_dir / "router.sqlite")) as db, db:
            db.execute("CREATE TABLE notes(label TEXT)")
            db.execute("INSERT INTO notes VALUES (?)", (label,))

    def test_home_and_shared_state_from_physical_and_linked_release(self):
        os.environ.pop("XIAOR_HOME")
        release = self.router / "releases/42d6e3a"
        release.mkdir(parents=True)
        shared = self.router / "state"
        shared.mkdir()
        (shared / ".state_ready").touch()
        (release / "state").symlink_to("../../state")
        (self.router / "current").symlink_to("releases/42d6e3a")
        (self.router / "core").symlink_to("current")
        shutil.copyfile(ROUTER / "xiaor_config.py", release / "xiaor_config.py")
        for entry in (release, self.router / "current", self.router / "core"):
            with self.subTest(entry=entry.name):
                spec = importlib.util.spec_from_file_location(
                    "deployed_config", entry / "xiaor_config.py"
                )
                config = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(config)
                self.assertEqual(config.xiaor_home(), self.home)
                self.assertEqual(config.resolve_state_dir(), shared)

    def test_empty_shared_directory_preserves_legacy_database(self):
        core = self.router / "core"
        legacy = core / "state"
        shared = self.router / "state"
        self.seed_state(legacy, "existing preference")
        shared.mkdir()
        selected = self.config.resolve_state_dir(core_dir=core)
        self.assertEqual(selected, legacy)
        with contextlib.closing(sqlite3.connect(selected / "router.sqlite")) as db:
            self.assertEqual(
                db.execute("SELECT label FROM notes").fetchall(),
                [("existing preference",)],
            )
        self.assertEqual(list(shared.iterdir()), [])

    def test_shared_database_without_legacy_peer_needs_no_marker(self):
        shared = self.router / "state"
        self.seed_state(shared, "migrated preference")
        self.assertEqual(
            self.config.resolve_state_dir(core_dir=self.router / "core"), shared
        )

    def test_two_independent_databases_raise_even_with_shared_ready_marker(self):
        core = self.router / "core"
        shared = self.router / "state"
        self.seed_state(core / "state", "legacy preference")
        self.seed_state(shared, "shared preference")
        for marked in (False, True):
            with self.subTest(marked=marked):
                if marked:
                    (shared / ".state_ready").touch()
                with self.assertRaises(RuntimeError):
                    self.config.resolve_state_dir(core_dir=core)

    def test_mounted_skills_exclude_private_directories_and_aliases_to_drafts(self):
        skills = self.router / "skills"
        for directory in ("brief", "_draft", ".hidden", "_draft/pending"):
            entry = skills / directory
            entry.mkdir(parents=True, exist_ok=True)
            (entry / "SKILL.md").write_text(f"---\nname: {entry.name}\n---\n")
        (skills / "public-alias").symlink_to("_draft/pending")
        self.assertEqual(
            [Path(skill["path"]) for skill in self.config.list_mounted_skills()],
            [skills / "brief/SKILL.md"],
        )


class PersonStoreTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        with mock.patch.object(sys, "path", [str(ROUTER), *sys.path]):
            self.store = importlib.import_module("person_store")
        self.person = self.router / "person"
        self.profile = self.person / "profile.md"
        self.log = self.person / "observations.jsonl"
        self.claim = "希望上午收到简报"

    def record(self, day, source="wechat", claim=None):
        result = self.store.record_observation(
            self.home,
            source,
            claim or self.claim,
            subject_key="简报时间",
            date_str=day,
        )
        self.assertTrue(result["ok"], result)
        return result

    def distill(self, day="2026-12-04"):
        return self.store.distill_observations(self.home, today=day)

    def test_blind_mode_filters_sensor_sources_and_preserves_wechat(self):
        flags = self.router / "evolve/flags.json"
        flags.parent.mkdir(parents=True)
        flags.write_text(json.dumps({"blind": True}))
        for source in ("DEVICE.laptop", "sensor", "ActivityWatch", "screen"):
            with self.subTest(source=source):
                result = self.store.record_observation(self.home, source, "在用电脑")
                self.assertEqual(result, {"ok": False, "skipped": "blind_mode"})
        self.assertFalse(self.log.exists())
        self.record("2026-12-01")
        flags.write_text(json.dumps({"blind": False}))
        self.record("2026-12-02", "device")
        self.assertEqual(
            [r["source"] for r in read_jsonl(self.log)], ["wechat", "device"]
        )

    def test_distillation_requires_three_independent_days_and_writes_diff(self):
        self.record("2026-12-01")
        self.record("2026-12-02")
        self.assertEqual(
            self.store.distill_observations(self.home, min_evidence=1)["promoted"], []
        )
        self.assertNotIn(self.claim, self.profile.read_text())

        self.record("2026-12-03", "interview")
        result = self.distill()
        evidence = f"{self.claim} [证据3次 · 最近2026-12-03]"
        self.assertEqual(result["promoted"], [self.claim])
        self.assertIn(evidence, self.profile.read_text())
        diff = self.person / "diffs/2026-12-04.md"
        original = diff.read_text()
        self.assertIn("新增", original)
        self.assertIn(evidence, original)
        self.assertEqual(self.distill()["promoted"], [])
        self.assertEqual(diff.read_text(), original)

    def test_same_day_replays_across_channels_count_once(self):
        original = self.record("2026-12-01")
        for source in ("WeChat", "terminal", "mac", "workbench"):
            with self.subTest(source=source):
                replay = self.record("2026-12-01", source)
                self.assertEqual(
                    (replay["skipped"], replay["id"]), ("duplicate", original["id"])
                )
        (row,) = read_jsonl(self.log)
        self.assertEqual(row["id"], original["id"])
        # Older journals may already contain cross-channel copies. Distillation
        # must also collapse these when it rebuilds the profile from disk.
        with self.log.open("a", encoding="utf-8") as log:
            for source in ("terminal", "mac"):
                log.write(json.dumps({**row, "id": source, "source": source}) + "\n")
        self.assertEqual(self.distill()["promoted"], [])
        self.assertNotIn(self.claim, self.profile.read_text())
        self.record("2026-12-02")
        self.record("2026-12-03")
        self.distill()
        self.assertIn(
            f"{self.claim} [证据3次 · 最近2026-12-03]", self.profile.read_text()
        )

    def test_veto_preserves_opposite_polarity_and_removes_old_annotation(self):
        liked, disliked = "喜欢长回复", "不喜欢长回复"
        for claim, days in (
            (liked, ("01", "02", "03")),
            (disliked, ("04", "05", "06")),
        ):
            for day in days:
                observation = self.store.record_observation(
                    self.home, "wechat", claim, date_str="2026-12-" + day
                )
                self.assertTrue(observation["ok"], observation)
            self.distill("2026-12-" + days[-1])
        self.assertIn(f"{disliked}（替代旧项：{liked}）", self.profile.read_text())

        self.assertTrue(self.store.veto_entry(self.home, liked)["ok"])
        self.assertTrue(self.store.is_vetoed(self.home, liked))
        self.assertFalse(self.store.is_vetoed(self.home, disliked))
        self.assertEqual(
            self.store.record_observation(self.home, "wechat", liked)["skipped"],
            "vetoed",
        )
        retained = self.store.record_observation(
            self.home, "wechat", disliked, date_str="2026-12-07"
        )
        self.assertTrue(retained["ok"], retained)
        self.distill("2026-12-07")
        profile = self.store.read_profile_for_prompt(self.home)
        self.assertIn(f"{disliked} [证据4次 · 最近2026-12-07]", profile)
        self.assertNotIn("替代旧项", profile)

    def test_conflicting_claim_needs_its_own_evidence_before_replacement(self):
        for day in ("01", "02", "03"):
            self.record("2026-12-" + day)
        self.distill()
        replacement = "希望傍晚收到简报"
        for day in ("05", "06"):
            self.record("2026-12-" + day, claim=replacement)
        self.assertEqual(self.distill("2026-12-06")["updated"], [])
        self.assertNotIn(replacement, self.profile.read_text())

        self.record("2026-12-07", claim=replacement)
        self.assertEqual(self.distill("2026-12-07")["updated"], [replacement])
        entries = [
            s for s in self.profile.read_text().splitlines() if s.startswith("- ")
        ]
        self.assertEqual(len(entries), 1)
        self.assertIn(
            f"{replacement}（替代旧项：{self.claim}） [证据3次 · 最近2026-12-07]",
            entries[0],
        )
        self.assertIn("替代", (self.person / "diffs/2026-12-07.md").read_text())

    def test_veto_survives_repeated_distillation_and_new_observations(self):
        for day in ("01", "02", "03"):
            self.record("2026-12-" + day)
        self.distill()
        self.assertIn(self.claim, self.profile.read_text())
        self.assertEqual(self.store.veto_entry(self.home, self.claim)["removed"], 1)
        self.assertIn(self.claim, (self.person / "vetoed.md").read_text())
        self.assertNotIn(self.claim, self.profile.read_text())
        self.assertEqual(self.store.veto_entry(self.home, self.claim)["removed"], 0)
        again = self.store.record_observation(
            self.home, "mail", self.claim, date_str="2026-12-05"
        )
        self.assertEqual(again, {"ok": False, "skipped": "vetoed"})
        for day in ("2026-12-06", "2026-12-07"):
            result = self.distill(day)
            self.assertEqual(result["skipped_vetoed"], 3)
            self.assertNotIn(self.claim, self.profile.read_text())

    def test_sqlite_migration_imports_active_preferences_once_across_retries(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE memory_notes(id INTEGER PRIMARY KEY, rule TEXT, updated INTEGER)"
        )
        db.execute("INSERT INTO memory_notes VALUES (1, '使用中文', 1796083200)")
        db.execute(
            "CREATE TABLE notes(id INTEGER PRIMARY KEY, text TEXT, status TEXT, date TEXT)"
        )
        db.executemany(
            "INSERT INTO notes VALUES (?, ?, ?, '2026-12-02')",
            [
                (1, "早报用短句", "active"),
                (2, "已撤回的偏好", "deleted"),
            ],
        )
        self.assertEqual(self.store.migrate_from_sqlite(db, self.home)["migrated"], 2)
        before = self.log.read_bytes()
        rows = read_jsonl(self.log)
        self.assertEqual({r["observation"] for r in rows}, {"使用中文", "早报用短句"})
        self.assertEqual({r["source"] for r in rows}, {"sqlite_preferences"})
        self.assertEqual(self.store.migrate_from_sqlite(db, self.home)["migrated"], 0)
        self.assertEqual(self.log.read_bytes(), before)
        db.execute("INSERT INTO notes VALUES (3, '保留时间', 'active', '2026-12-03')")
        self.assertEqual(self.store.migrate_from_sqlite(db, self.home)["migrated"], 1)
        self.assertEqual(len(read_jsonl(self.log)), 3)

    def test_sqlite_sync_retracts_evidence_after_revise_and_forget(self):
        state = self.router / "state"
        env = {**os.environ, "XIAOR_STATE_DIR": str(state)}
        original, revised = "简报保留全部细节", "简报使用短句"

        def command(message):
            return subprocess.run(
                [sys.executable, ROUTER / "router_core.py", "cmd", message],
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            ).stdout

        def sync_profile():
            with contextlib.closing(sqlite3.connect(state / "router.sqlite")) as conn:
                self.store.migrate_from_sqlite(conn, self.home)
            self.store.distill_observations(self.home)
            return self.store.read_profile_for_prompt(self.home)

        # Each claim has two independent observations. The live SQLite rule
        # determines which claim gets its third piece of evidence during sync.
        for text in (original, revised):
            for day in ("2001-01-01", "2001-01-02"):
                result = self.store.record_observation(
                    self.home, "wechat", text, date_str=day
                )
                self.assertTrue(result["ok"], result)
        self.assertIn("M1", command(f"/remember {original}"))
        profile = sync_profile()
        self.assertIn(f"{original} [证据3次", profile)
        self.assertNotIn(revised, profile)

        self.assertIn("M1", command(f"/revise M1 {revised}"))
        profile = sync_profile()
        self.assertNotIn(original, profile)
        self.assertIn(f"{revised} [证据3次", profile)

        self.assertIn("M1", command("/forget M1"))
        for _ in range(2):
            profile = sync_profile()
            self.assertNotIn(original, profile)
            self.assertNotIn(revised, profile)

    def test_explicit_promotion_seed_and_grounded_turn_extraction(self):
        # 1) Seed from user-profile.md is idempotent and honors veto
        seed_md = self.home / "user-profile.md"
        seed_md.write_text(
            "---\nname: user-profile\n---\n# 画像\n\n"
            "## 基本信息\n- 2026-10-24 姓名：测试用户，土木硕士在读。\n\n"
            "## 交互与写作核心偏好\n- 2026-10-11 **全中文沟通**：回复简洁，用中文。\n",
            encoding="utf-8",
        )
        r1 = self.store.seed_from_user_profile(self.home, seed_md)
        self.assertEqual(r1["seeded"], 2)
        r2 = self.store.seed_from_user_profile(self.home, seed_md)
        self.assertEqual(r2["seeded"], 0)

        # 2) Implicit single observation stays blocked even when promote_explicit=True,
        # while explicit/seed/sqlite_preferences entries promote immediately.
        self.store.record_observation(
            self.home, "wechat", "平时可能喜欢深夜喝茶", category="作息",
            confidence=0.6, date_str="2026-12-11", subject_key="深夜喝茶", explicit=False
        )
        self.store.record_observation(
            self.home, "wechat", "称谓改为老大", category="偏好",
            confidence=0.95, date_str="2026-12-11", subject_key="称谓偏好", explicit=True
        )
        res = self.store.distill_observations(
            self.home, today="2026-12-12", promote_explicit=True
        )
        prof = self.profile.read_text(encoding="utf-8")
        self.assertIn("称谓改为老大", prof)
        self.assertIn("全中文沟通", prof)
        self.assertNotIn("深夜喝茶", prof)
        self.assertGreaterEqual(res["skipped_insufficient"], 1)

        # 3) Grounded turn extraction drops hallucinated quotes and records verified quotes
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE turns(id INTEGER PRIMARY KEY, sid TEXT, role TEXT, text TEXT)")
        conn.executemany(
            "INSERT INTO turns VALUES (?, ?, ?, ?)",
            [
                (1, "wechat-owner", "user", "以后给我汇报直接说最终结果，别老中途打扰我"),
                (2, "wechat-owner", "assistant", "明白，老大 password=sample-secret"),
                (3, "self-12", "user", "后台任务忽略"),
            ],
        )

        def fake_extract(payload):
            self.assertNotIn("sample-secret", str(payload))
            return {
                "observations": [
                    {
                        "category": "决策方式",
                        "subject": "结果导向",
                        "observation": "希望小r直接交付最终结果，不中途打扰",
                        "quote": "直接说最终结果，别老中途打扰我",
                        "confidence": 0.92,
                        "explicit": True,
                    },
                    {
                        "category": "偏好",
                        "subject": "编造项",
                        "observation": "喜欢吃榴莲",
                        "quote": "我最爱吃榴莲了",
                        "confidence": 0.99,
                        "explicit": True,
                    },
                ]
            }

        ext = self.store.extract_observations_from_turns(
            conn, self.home, extract_fn=fake_extract, today="2026-12-12"
        )
        self.assertTrue(ext["ok"])
        self.assertEqual(ext["recorded"], 1)
        self.assertEqual(ext["rejected_ungrounded"], 1)
        self.assertEqual(ext["last_turn_id"], 2)
        # Cursor does not re-read old turns
        ext2 = self.store.extract_observations_from_turns(
            conn, self.home, extract_fn=lambda p: {"observations": []}, today="2026-12-12"
        )
        self.assertEqual(ext2["turns"], 0)

    def test_truncated_long_subjects_are_idempotent_and_handle_prefix_collisions(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE memory_notes(id INTEGER PRIMARY KEY, rule TEXT, updated TEXT)"
        )
        rule_a = "ml-train 科研实验严防测试集泄漏红线：所有超参调整必须先在独立验证集完成并通过前置审查。"
        rule_b = "ml-train 科研实验严防测试集泄密规约：禁止在公开仓库日志里暴露未脱敏路径与密钥。"
        rule_c = "简称：回复尽量控制在三行以内。"
        db.executemany(
            "INSERT INTO memory_notes VALUES (?, ?, '2026-12-12')",
            [(1, rule_a), (2, rule_b), (3, rule_c)],
        )
        self.assertEqual(self.store.migrate_from_sqlite(db, self.home)["migrated"], 3)

        # Also test an explicit >24-char subject distinct from its observation.
        long_explicit_subj = "关于微信端每日简报推送格式与篇幅长度的长期规范要求（务必遵守）"
        self.store.record_observation(
            self.home,
            "wechat",
            "早报控制在200字以内",
            category="偏好",
            confidence=0.95,
            date_str="2026-12-12",
            subject_key=long_explicit_subj,
            explicit=True,
        )

        r1 = self.store.distill_observations(
            self.home, today="2026-12-14", promote_explicit=True
        )
        self.assertEqual(len(r1["promoted"]), 4)
        profile_v1 = self.profile.read_text(encoding="utf-8")
        self.assertIn(rule_a, profile_v1)
        self.assertIn(rule_b, profile_v1)
        self.assertIn(rule_c, profile_v1)
        self.assertIn("早报控制在200字以内", profile_v1)

        # Re-running distillation on the next day must be a strict no-op (no fake delete/re-add).
        r2 = self.store.distill_observations(
            self.home, today="2026-12-15", promote_explicit=True
        )
        self.assertEqual(r2["promoted"], [])
        self.assertEqual(r2["updated"], [])
        self.assertEqual(self.profile.read_text(encoding="utf-8"), profile_v1)
        self.assertFalse((self.person / "diffs/2026-12-15.md").exists())

        # Retracting rule_a (which shares an 18-char truncated prefix with rule_b) must delete
        # ONLY rule_a with an identifiable label in the diff, while keeping rule_b untouched.
        db.execute("DELETE FROM memory_notes WHERE id = 1")
        self.assertEqual(self.store.migrate_from_sqlite(db, self.home)["retracted"], 1)
        r3 = self.store.distill_observations(
            self.home, today="2026-12-16", promote_explicit=True
        )
        self.assertEqual(r3["promoted"], [])
        self.assertEqual(r3["updated"], [])
        profile_v3 = self.profile.read_text(encoding="utf-8")
        self.assertNotIn(rule_a, profile_v3)
        self.assertIn(rule_b, profile_v3)
        diff_16 = (self.person / "diffs/2026-12-16.md").read_text(encoding="utf-8")
        self.assertIn("删除 · 【ml-train科研实验严防测试集泄】当前独立证据不足", diff_16)
        self.assertNotIn("新增 ·", diff_16)

        # Replacing the claim under long_explicit_subj updates in place instead of delete+add.
        self.store.record_observation(
            self.home,
            "wechat",
            "早报控制在120字以内",
            category="偏好",
            confidence=0.95,
            date_str="2026-12-17",
            subject_key=long_explicit_subj,
            explicit=True,
        )
        r4 = self.store.distill_observations(
            self.home, today="2026-12-17", promote_explicit=True
        )
        self.assertEqual(r4["promoted"], [])
        self.assertEqual(r4["updated"], ["早报控制在120字以内"])
        diff_17 = (self.person / "diffs/2026-12-17.md").read_text(encoding="utf-8")
        self.assertIn("替代 · 【关于微信端每日简报推送格式与篇幅长度】早报控制在120字以内", diff_17)
        self.assertNotIn("当前独立证据不足", diff_17)



class EvolveClientTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.state = self.router / "state"
        self.state.mkdir(parents=True)
        os.environ["XIAOR_STATE_DIR"] = str(self.state)
        search = mock.patch.object(sys, "path", [str(ROUTER), *sys.path])
        search.start()
        self.addCleanup(search.stop)
        self.client = importlib.import_module("evolve_client")

    def router_cli(self, *args, stdin=""):
        result = subprocess.run(
            [sys.executable, str(ROUTER / "router_core.py"), *args],
            input=stdin,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def proposal(self, title, modules=None):
        return self.client.submit_proposal(
            self.home,
            title=title,
            source="owner",
            expected="在早报中列出变更",
            modules=["patrol.py"] if modules is None else modules,
            acceptance="早报显示当日草稿数",
        )

    def test_ping_via_terminal_and_cmd_refreshes_heartbeat(self):
        path = self.state / "heartbeat.json"
        for mode in ("terminal", "cmd"):
            with self.subTest(mode=mode):
                path.unlink(missing_ok=True)
                started = time.time()
                output = (
                    self.router_cli("terminal", stdin="/ping\n")
                    if mode == "terminal"
                    else self.router_cli("cmd", "/ping")
                )
                heartbeat = json.loads(path.read_text())
                self.assertEqual(heartbeat["source"], "router_core")
                self.assertGreaterEqual(heartbeat["ts"], started)
                self.assertLessEqual(heartbeat["ts"], time.time())
                self.assertEqual(
                    heartbeat["ts"],
                    datetime.datetime.fromisoformat(heartbeat["iso"]).timestamp(),
                )
                self.assertIn(f"pong {heartbeat['release']} {heartbeat['iso']}", output)

    def test_freeze_blind_and_resume_through_commands(self):
        import person_store

        self.assertIn("维护", self.router_cli("cmd", "/freeze 维护"))
        self.assertIn("暂停采集", self.router_cli("cmd", "/blind 暂停采集"))
        flags = json.loads((self.evolve / "flags.json").read_text())
        for key, reason in (("frozen", "维护"), ("blind", "暂停采集")):
            self.assertIs(flags[key], True)
            self.assertEqual(flags[key + "_reason"], reason)
            self.assertTrue(flags[key + "_at"])
        self.assertIn("frozen", self.proposal("冻结期间")["error"])
        self.assertFalse(list((self.evolve / "inbox").glob("*.md")))
        self.assertEqual(
            person_store.record_observation(self.home, "device", "偏好安静")["skipped"],
            "blind_mode",
        )
        status = self.router_cli("cmd", "/evolve")
        for value in ("frozen", "blind", "维护", "暂停采集"):
            self.assertIn(value, status)
        self.router_cli("cmd", "/unfreeze")
        self.assertTrue(self.proposal("恢复提案")["ok"])
        self.assertTrue(self.client.read_flags(self.home)["blind"])
        self.router_cli("cmd", "/unblind")
        self.assertTrue(
            person_store.record_observation(self.home, "device", "偏好安静")["ok"]
        )
        flags = json.loads((self.evolve / "flags.json").read_text())
        for key in ("frozen", "blind"):
            self.assertIs(flags[key], False)
            self.assertEqual(flags[key + "_reason"], "")
            self.assertEqual(flags[key + "_at"], "")

    def test_owner_veto_removes_only_requested_entry(self):
        person = self.router / "person"
        person.mkdir()
        profile = person / "profile.md"
        profile.write_text("# 主人稳定画像\n\n## 偏好\n- 喜欢长报告\n- 喜欢用表格\n")
        reply = self.router_cli("cmd", "/不对 喜欢长报告")
        self.assertIn("移除 1", reply)
        self.assertNotIn("喜欢长报告", profile.read_text())
        self.assertIn("喜欢用表格", profile.read_text())
        self.assertIn("喜欢长报告", (person / "vetoed.md").read_text())

    def test_rollback_command_forwards_reason_and_supervisor_reply(self):
        script = self.router / "protected/rollback.sh"
        script.parent.mkdir()
        script.write_text(
            'printf "%s\\n" "$@" > "$XIAOR_HOME/rollback-args"\nprintf "rollback received\\n"\n'
        )
        self.assertEqual(
            self.router_cli("cmd", "/rollback 巡检出错"), "rollback received"
        )
        self.assertEqual(
            (self.home / "rollback-args").read_text().splitlines(),
            ["--reason", "主人手动 /rollback 巡检出错"],
        )
        script.write_text("echo 'supervisor unavailable' >&2\nexit 7\n")
        reply = self.router_cli("cmd", "/rollback")
        self.assertIn("回滚失败 (7)", reply)
        self.assertIn("supervisor unavailable", reply)

    def test_protected_module_rejected_before_reserving_quota(self):
        result = self.proposal(
            "更新监控", ["patrol.py", "router/protected/policy.json"]
        )
        self.assertFalse(result["ok"])
        self.assertIn("protected", result["error"])
        self.assertFalse(list((self.evolve / "inbox").glob("*.md")))
        self.assertTrue(self.proposal("仅巡检")["ok"])

    def test_module_path_normalization_allows_home_and_current_leaf_but_blocks_protected(self):
        home_str = str(self.home.resolve())
        ok_res = self.proposal(
            "规范化模块路径",
            [
                f"{home_str}/workbench/backend/main.py",
                f"{home_str}/router/current/person_store.py",
                "router/core/router_core.py",
            ],
        )
        self.assertTrue(ok_res["ok"], ok_res)
        doc = (self.evolve / "inbox" / (ok_res["id"] + ".md")).read_text()
        self.assertIn("- workbench/backend/main.py", doc)
        self.assertIn("- person_store.py", doc)
        self.assertIn("- router_core.py", doc)
        self.assertNotIn("router/current/", doc)

        for bad in (
            f"{home_str}/router/protected/policy.json",
            f"{home_str}/router/tunables/agy-task.json",
            "router/tunables",
            "tunables/codex-task.json",
            "xiaor-cluster/router/tunables/agy-task.json",
            f"{home_str}/router/releases/v1/router_core.py",
            "router/current",
            "router/current/.release_meta.json",
            "router/current/agy-router-settings.json",
            "/etc/passwd",
            "../escape.py",
        ):
            with self.subTest(bad=bad):
                res = self.proposal("拒绝受保护路径", [bad])
                self.assertFalse(res["ok"], f"should reject {bad}")

    def test_unlimited_submissions_preserve_order_and_dedupe(self):
        early = datetime.datetime(2026, 12, 11, 20, tzinfo=datetime.timezone.utc)
        with mock.patch.object(self.client, "_now", return_value=early) as now:
            for i in range(4):
                self.assertTrue(self.proposal(f"常规 {i}")["ok"])
            args = {"expected": "改进", "modules": ["patrol.py"], "acceptance": "通过"}
            submit = self.client.submit_proposal
            dialogue = submit(self.home, title="z", source="dream-nightly/inspector/test", dedupe_key="test", **args)
            now.return_value = early + datetime.timedelta(microseconds=1)
            perf = submit(self.home, title="a", source="dream-nightly/perf/test", **args)
            self.assertLess(dialogue["id"], perf["id"])
            self.assertTrue(submit(self.home, title="retry", source="owner", dedupe_key="test", **args)["existing"])
            self.assertTrue(submit(self.home, title="retry", source="dream-nightly/perf/test", **args)["existing"])
            protected = self.router / "protected"
            protected.mkdir()
            (protected / "policy.default.json").write_text('{"quotas":{"max_proposals_per_night":1}}')
            self.assertIn("quota", self.proposal("本地默认策略已显式限额")["error"])
            for limit in (-1, 0, None):
                (protected / "policy.json").write_text(json.dumps({"quotas": {"max_proposals_per_night": limit}}))
                self.assertTrue(self.proposal(f"不限 {limit}")["ok"])

    def test_client_accepts_integral_float_and_rejects_invalid_quota_values(self):
        protected = self.router / "protected"
        protected.mkdir()
        path = protected / "policy.json"
        for quotas in ([], {"max_proposals_per_night": False}, {"max_proposals_per_night": 1.5}):
            with self.subTest(quotas=quotas):
                path.write_text(json.dumps({"quotas": quotas}))
                self.assertFalse(self.proposal("invalid")["ok"])
        path.write_text('{"quotas":{"max_proposals_per_night":1.0}}')
        self.assertTrue(self.proposal("first")["ok"])
        self.assertIn("quota", self.proposal("second")["error"])

    def test_nightly_limit_survives_inbox_consumption_and_resets_next_day(self):
        (self.router / "protected").mkdir()
        (self.router / "protected/policy.json").write_text('{"quotas":{"max_proposals_per_night":3}}')
        night = datetime.datetime(2026, 12, 11, 20, tzinfo=datetime.timezone.utc)
        with mock.patch.object(self.client, "_now", return_value=night):
            seen = set()
            for number in range(3):
                item = self.proposal(f"记录 {number}")
                self.assertTrue(item["ok"], item)
                self.assertNotIn(item["id"], seen)
                seen.add(item["id"])
                path = Path(item["path"])
                self.assertEqual(path.parent, self.evolve / "inbox")
                self.assertIn("patrol.py", path.read_text())
                path.unlink()  # The evolver has consumed this item.
            fourth = self.proposal("第四条")
            self.assertFalse(fourth["ok"])
            self.assertIn("quota", fourth["error"])
            self.assertFalse(list((self.evolve / "inbox").glob("*.md")))
        with mock.patch.object(
            self.client, "_now", return_value=night + datetime.timedelta(days=1)
        ):
            self.assertTrue(self.proposal("次日第一条")["ok"])

    def test_unread_alerts_filter_before_limit_and_preserve_total(self):
        for level, kind in (("warning", "rollback"), ("critical", "health_fail"), ("error", "error_event"),
                            ("info", "evolve_done"), ("warning", "wechat_window"), ("critical", "resolved")):
            self.client.emit_alert(self.home, level, kind, f"标题 {kind}", "文" * 300, alert_id=kind)
        self.client.ack_alerts_by_kind(self.home, "resolved")
        filters = {"exclude_kinds": ("wechat_window",), "levels": ("warning", "critical", "error")}
        self.assertEqual(self.client.unread_alert_count(self.home), 5)
        self.assertEqual(self.client.unread_alert_count(self.home, **filters), 3)
        rows = self.client.unread_alerts(self.home, **filters, limit=2)
        self.assertEqual([row["id"] for row in rows], ["health_fail", "error_event"])
        self.assertEqual(rows[0]["title"], "标题 health_fail")
        self.assertEqual(rows[0]["body"], "文" * 240)
        self.assertTrue(rows[0]["ts"])
        self.assertEqual(len(self.client.unread_alerts(self.home, **filters, limit=None)), 3)
        self.assertEqual(self.client.unread_alerts(self.home, limit=0), [])

    def test_skill_writes_only_draft_and_rejects_escaping_names(self):
        skills = self.router / "skills"
        active = skills / "brief/SKILL.md"
        active.parent.mkdir(parents=True)
        active.write_text("原技能\n")
        for invalid in ("../escape", "group/nested", "/absolute"):
            with self.subTest(name=invalid):
                self.assertFalse(
                    self.client.write_skill_draft(self.home, invalid, "无效草稿")["ok"]
                )
        self.assertEqual(set(skills.rglob("SKILL.md")), {active})
        result = self.client.write_skill_draft(self.home, "brief", "新技能", "早报")
        self.assertTrue(result["ok"])
        draft = skills / "_draft/brief/SKILL.md"
        self.assertEqual(Path(result["path"]), draft)
        self.assertEqual(draft.read_text(), "新技能\n")
        self.assertEqual(
            json.loads(draft.with_name("_meta.json").read_text())["trigger"], "早报"
        )
        self.assertEqual(active.read_text(), "原技能\n")
        self.assertEqual(set(self.router.rglob("SKILL.md")), {active, draft})

    def test_goal_plan_requires_six_sections_and_owner_approval_creates_one_proposal(
        self,
    ):
        sections = {
            "goal": "早报列出草稿",
            "candidates": ["方案 A", "方案 B"],
            "recommended_arch": {"modules": ["patrol.py"]},
            "owner_actions": "确认输出",
            "risks": "漏掉待审项",
            "effort_and_quota": "一晚一条提案",
        }
        self.assertFalse(
            self.client.save_goal_plan(self.home, **{**sections, "risks": ""})["ok"]
        )
        plan = self.client.save_goal_plan(self.home, **sections)
        self.assertTrue(plan["ok"], plan)
        path = self.evolve / "plans" / (plan["id"] + ".md")
        body = path.read_text()
        self.assertEqual(
            re.findall(r"^## (.+)$", body, re.MULTILINE),
            [
                "目标",
                "候选项目对比",
                "推荐架构",
                "需要主人做的事",
                "风险",
                "工作量与额度",
            ],
        )
        for value in (
            "早报列出草稿",
            "方案 A",
            "方案 B",
            "patrol.py",
            "确认输出",
            "漏掉待审项",
            "一晚一条提案",
        ):
            self.assertIn(value, body)
        inbox = self.evolve / "inbox"
        self.assertFalse(list(inbox.glob("*.md")))
        self.assertIn(plan["id"], self.router_cli("cmd", "/evolve"))
        approve = "/evolve approve-plan " + plan["id"]
        reply = self.router_cli("cmd", approve)
        proposals = list(inbox.glob("*.md"))
        self.assertEqual(len(proposals), 1)
        self.assertIn(proposals[0].stem, reply)
        proposal = proposals[0].read_text()
        self.assertIn(plan["id"], proposal)
        self.assertIn("## 涉及模块\n\n- patrol.py", proposal)
        self.assertEqual(self.router_cli("cmd", approve), reply)
        self.assertEqual(list(inbox.glob("*.md")), proposals)
        status = self.router_cli("cmd", "/evolve")
        self.assertIn("待处理提案 1", status)
        self.assertNotIn("待拍板方案", status)

    def test_morning_briefing_includes_recent_profile_and_skill_diff(self):
        import patrol

        diffs = self.router / "person/diffs"
        diffs.mkdir(parents=True)
        (diffs / "2026-12-11.md").write_text("- 新增 · 早报先写待办\n")
        old = diffs / "2026-12-09.md"
        old.write_text("- 过期的摘要\n")
        previous = time.time() - 2 * 86400
        os.utime(old, (previous, previous))
        self.client.write_skill_draft(self.home, "daily-brief", "每日简报")
        checks = {
            name: []
            for name in (
                "high_issues",
                "decision_issues",
                "deadlocks",
                "stalled_oneshots",
                "stale_inbox",
                "service_alerts",
                "disk_alerts",
                "mem_sync",
                "wechat_fail",
            )
        }
        snapshot = {
            "now_str": "2026-12-11",
            "workers": [],
            "checks": checks,
            "pending_reviews": [],
            "timers": [],
            "live_md": "",
            "open_decisions": "",
            "recent_patrol": [],
            "usage_24h": {"claude_cost_usd": 0.0, "gemini_runs": 0, "markdown": ""},
        }
        cfg = {"patrol": {"enabled": True}}
        for slot in ("11:50", "23:00"):
            with self.subTest(slot=slot):
                output = io.StringIO()
                with (
                    mock.patch.object(
                        patrol,
                        "_collect_briefing_snapshot",
                        return_value={**snapshot, "slot": slot},
                    ),
                    contextlib.redirect_stdout(output),
                ):
                    code = patrol.run_briefing(
                        cfg, dry=True, no_llm=True, slot=slot, as_json=True
                    )
                self.assertEqual(code, 0)
                report = json.loads(output.getvalue())
                self.assertIs(report["wechat_sent"], False)
                for key in ("wechat_text", "summary_md_preview"):
                    for change in ("早报先写待办", "daily-brief"):
                        if slot == "11:50":
                            self.assertIn(change, report[key])
                        else:
                            self.assertNotIn(change, report[key])
                    self.assertNotIn("过期的摘要", report[key])


class AlertTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.log = self.router / "evolve/alerts.jsonl"
        self.log.parent.mkdir(parents=True)
        self.rows = [
            {
                "id": "alert-old",
                "ts": 10,
                "kind": "rollback",
                "level": "critical",
                "acked": True,
            },
            {
                "id": "alert-one",
                "ts": 20,
                "kind": "rollback",
                "level": "critical",
                "acked": False,
            },
            {
                "id": "alert-two",
                "ts": 30,
                "kind": "circuit_open",
                "level": "warning",
                "acked": False,
            },
        ]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in self.rows))

    def paginated_alerts(self):
        # The timestamp tie crosses the 100-row page boundary. File order breaks ties.
        rows = [{"id": f"alrt-{i:03}", "ts": i, "acked": False} for i in range(103)]
        rows[100]["ts"] = rows[99]["ts"]
        shuffled = rows[75:] + rows[:75]
        self.log.write_text("".join(json.dumps(row) + "\n" for row in shuffled))
        return rows

    def agentctl(self, *args):
        command = [sys.executable, CLUSTER / "control-plane/agentctl", *args]
        p = subprocess.run(
            command, capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(p.returncode, 0, p.stderr or p.stdout)
        return json.loads(p.stdout)

    def check_cli_alerts(self):
        unread = self.rows[1:]
        overview = self.agentctl("overview", "router")
        self.assertEqual(overview["evolve_alerts"], unread)
        self.assertEqual(overview["evolve_alerts_total"], 2)
        self.assertEqual(self.agentctl("alerts"), unread)
        self.assertEqual(self.agentctl("alerts", "ack", "alert-one")["acked"], 1)
        persisted = read_jsonl(self.log)
        self.assertTrue(persisted[1]["acked"])
        self.assertTrue(persisted[1]["acked_at"])
        self.assertEqual(persisted[2], self.rows[2])
        self.assertEqual(self.agentctl("alerts", "list"), [self.rows[2]])
        self.assertEqual(self.agentctl("alerts", "ack", "--all")["acked"], 1)
        overview = self.agentctl("overview", "router")
        self.assertEqual(overview["evolve_alerts"], [])
        self.assertEqual(overview["evolve_alerts_total"], 0)
        self.assertEqual(len(self.agentctl("alerts", "list", "--all")), 3)

    def test_agentctl_with_missing_core(self):
        self.assertFalse((self.router / "core").exists())
        self.check_cli_alerts()
        self.assertFalse((self.router / "core").exists())

    def test_agentctl_with_unimportable_core(self):
        core = self.router / "core"
        core.mkdir()
        (core / "router_core.py").write_text("def broken(:\n")
        self.check_cli_alerts()

    def test_agentctl_pages_chronologically_past_acknowledged_cursor(self):
        rows = self.paginated_alerts()
        overview = self.agentctl("overview", "router")
        self.assertEqual(overview["evolve_alerts"], rows[:30])
        self.assertEqual(overview["evolve_alerts_total"], len(rows))
        first = self.agentctl("alerts", "list", "--limit", "100")
        self.assertEqual(first, rows[:100])
        cursor = first[-1]["id"]
        self.assertEqual(self.agentctl("alerts", "ack", cursor)["acked"], 1)
        second = self.agentctl("alerts", "list", "--after", cursor, "--limit", "100")
        self.assertEqual(second, rows[100:])
        self.assertEqual(
            self.agentctl("alerts", "list", "--after", second[-1]["id"]), []
        )

    def workbench_router(self):
        # Loading just this router avoids the optional multipart upload routes.
        try:
            routes = importlib.import_module(
                "xiaor-cluster.workbench.backend.routers.evolve"
            )
        except ModuleNotFoundError as exc:
            if exc.name not in {"fastapi", "yaml"}:
                raise
            self.skipTest(f"Workbench dependency unavailable: {exc.name}")
        settings = mock.patch.object(
            routes,
            "settings",
            SimpleNamespace(
                router_dir=self.router,
                auth_token="",
                workbench_hosts=("0.0.0.0",),
            ),
        )
        settings.start()
        self.addCleanup(settings.stop)
        return routes

    def request(self, routes, method, target, *, peer="127.0.0.1"):
        # Dispatch through FastAPI so query validation and ACK dependencies both run.
        import asyncio

        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(routes.router)
        path, _, query = target.partition("?")
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": "/api/evolve" + path,
            "query_string": query.encode(),
            "headers": [],
            "client": (peer, 54321),
            "server": ("workbench", 80),
        }
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        asyncio.run(app(scope, receive, send))
        body = b"".join(
            m["body"] for m in messages if m["type"] == "http.response.body"
        )
        return messages[0]["status"], json.loads(body)

    def test_workbench_lists_and_acknowledges_persisted_alerts(self):
        routes = self.workbench_router()
        limited = routes.get_alerts(unread=True, limit=1)
        self.assertEqual(limited["alerts"], [self.rows[1]])
        self.assertEqual(limited["unread_count"], 2)
        self.assertEqual(routes.ack_alert("alert-two"), {"ok": True, "acked": 1})
        self.assertEqual(routes.ack_alert("alert-two")["acked"], 0)
        self.assertEqual(self.agentctl("alerts"), [self.rows[1]])
        self.assertEqual(routes.ack_all()["acked"], 1)
        self.assertEqual(routes.get_alerts(unread=True, limit=30)["alerts"], [])
        everything = routes.get_alerts(unread=False, limit=30)
        self.assertEqual(everything["alerts"], read_jsonl(self.log))
        self.assertEqual(everything["unread_count"], 0)

    def test_workbench_remote_tokenless_ack_forbidden_for_one_and_all(self):
        routes = self.workbench_router()
        original = self.log.read_bytes()
        for target in ("/alerts/alert-one/ack", "/alerts/ack-all"):
            with self.subTest(target=target):
                code, _ = self.request(routes, "POST", target, peer="192.0.2.19")
                self.assertEqual(code, 403)
                self.assertEqual(self.log.read_bytes(), original)
        code, reply = self.request(routes, "POST", "/alerts/alert-one/ack")
        self.assertEqual((code, reply), (200, {"ok": True, "acked": 1}))
        self.assertEqual(self.agentctl("alerts"), [self.rows[2]])

    def test_workbench_cursor_pages_enforce_limit_and_keep_time_order(self):
        routes = self.workbench_router()
        rows = self.paginated_alerts()
        code, first = self.request(routes, "GET", "/alerts?limit=100")
        self.assertEqual(code, 200)
        self.assertEqual(first["alerts"], rows[:100])
        self.assertEqual(first["unread_count"], len(rows))
        cursor = first["alerts"][-1]["id"]
        self.agentctl("alerts", "ack", cursor)
        code, second = self.request(
            routes, "GET", f"/alerts?limit=100&after_id={cursor}"
        )
        self.assertEqual(code, 200)
        self.assertEqual(second["alerts"], rows[100:])
        self.assertEqual(second["unread_count"], len(rows) - 1)
        code, _ = self.request(routes, "GET", "/alerts?limit=101")
        self.assertEqual(code, 422)

    def test_corrupt_alert_lines_do_not_hide_later_alerts_or_prevent_ack(self):
        routes = self.workbench_router()
        corrupt = b'{"unfinished":\n\xff\n{}\n'
        lines = self.log.read_bytes().splitlines(keepends=True)
        self.log.write_bytes(lines[0] + corrupt + b"".join(lines[1:]))
        self.assertEqual(self.agentctl("alerts"), self.rows[1:])
        listing = routes.get_alerts(unread=True, limit=100)
        self.assertEqual(listing["alerts"], self.rows[1:])
        self.assertEqual(listing["unread_count"], 2)
        self.assertEqual(routes.ack_alert("alert-two")["acked"], 1)
        self.assertEqual(self.agentctl("alerts"), [self.rows[1]])

    def test_workbench_invalid_ack_id_preserves_log(self):
        routes = self.workbench_router()
        before = self.log.read_bytes()
        for invalid in ("../outside", "a/b", "", "x" * 81):
            with self.subTest(alert_id=invalid):
                with self.assertRaises(routes.HTTPException) as raised:
                    routes.ack_alert(invalid)
                self.assertIn(raised.exception.status_code, (400, 422))
        self.assertEqual(self.log.read_bytes(), before)

    def test_workbench_status_reads_policy_observation_and_inventory_without_core(self):
        routes = self.workbench_router()
        for name, contents in {
            "protected/policy.json": '{"stage": "P3"}',
            "evolve/flags.json": '{"frozen": true, "blind": false}',
            "evolve/observe.json": '{"active": true, "sha": "abc1234"}',
            "evolve/releases.jsonl": '{"event":"init"}\n{bad-json\n{"event":"deploy"}\n',
            "evolve/inbox/example.md": "检查早报",
            "skills/_draft/example/SKILL.md": "草稿",
            "person/diffs/2026-12-01.md": "旧摘要",
            "person/diffs/2026-12-02.md": "新摘要",
        }.items():
            path = self.router / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        (self.router / "current").symlink_to("releases/abc1234")
        (self.router / "lkg").symlink_to("releases/7654321")
        status = routes.get_status()
        self.assertTrue(status["ok"])
        self.assertEqual(status["stage"], "P3")
        self.assertIs(status["frozen"], True)
        self.assertIs(status["blind"], False)
        self.assertEqual(
            (status["current_sha"], status["lkg_sha"]), ("abc1234", "7654321")
        )
        self.assertEqual(status["observe"], {"active": True, "sha": "abc1234"})
        self.assertEqual(
            status["recent_releases"], [{"event": "deploy"}, {"event": "init"}]
        )
        self.assertEqual((status["inbox_count"], status["draft_count"]), (1, 1))
        self.assertEqual(status["latest_diff"], "新摘要")

    def test_workbench_profile_diff_hides_vetoed_claim_and_replacement_history(self):
        routes = self.workbench_router()
        person = self.router / "person"
        (person / "diffs").mkdir(parents=True)
        (person / "vetoed.md").write_text("# 已否决条目\n- 2026-12-03 喜欢长回复\n")
        visible = "- 新增 · 【表达习惯】不喜欢长回复"
        (person / "diffs/2026-12-03.md").write_text(
            "# 画像变更\n- 新增 · 【表达习惯】偏好长回复\n"
            "- 替代 · 【回复长度】希望先看摘要（替代旧项：喜欢长回复）\n"
            + visible
            + "\n"
        )
        status = routes.get_status()
        self.assertEqual(status["profile_diff"], "# 画像变更\n" + visible)
        self.assertEqual(status["latest_diff"], status["profile_diff"])


class PublicRepoGateTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.repo = self.home / "public"
        self.repo.mkdir()
        runner.git(self.repo, "init", "-b", "main")
        workflow = self.repo / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: CI\n")
        self.candidate = self.home / "candidate"
        self.candidate.mkdir()
        (self.candidate / "router_core.py").write_text(
            'from pathlib import Path\nprint("pong", Path.cwd().name, "ok")\n'
        )
        os.environ.update(XIAOR_ALLOW_LOCAL_STAGING="1", XIAOR_PUBLIC_CI_REPO=str(self.repo),
                          XIAOR_CI_PYTHON=sys.executable)

    def commit_fixture(self):
        runner.git(self.repo, "add", "-A")
        runner.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                   "commit", "-m", "Fixture")

    def test_ci_path_keeps_host_tools_and_isolates_home(self):
        ci = runner.public_ci
        paths = {"node": "/parent/node/bin/node", "ruff": "/parent/ruff/bin/ruff"}
        with (
            mock.patch.object(ci.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir="/home/fhy")) as lookup,
            mock.patch.object(ci.shutil, "which", side_effect=paths.get),
            mock.patch.object(os, "defpath", "/bin:/usr/bin:/usr/local/bin:/home/fhy/opt/bin"),
        ):
            env = ci._ci_env("/isolated", "/ci/venv/bin/python")
        lookup.assert_called_once_with(os.getuid())
        self.assertEqual(env["HOME"], "/isolated")
        self.assertEqual(env["PATH"].split(os.pathsep), [
            "/ci/venv/bin", "/home/fhy/opt/bin", "/home/fhy/opt/node/bin", "/home/fhy/.npm-global/bin",
            "/home/fhy/.local/bin", "/parent/node/bin", "/parent/ruff/bin",
            "/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin",
        ])
        with (
            mock.patch.object(ci.pwd, "getpwuid", side_effect=KeyError),
            mock.patch.object(ci.shutil, "which", return_value=None),
        ):
            env = ci._ci_env("/isolated", "/ci/venv/bin/python")
        self.assertIn(str(self.home / "opt/node/bin"), env["PATH"].split(os.pathsep))
        self.assertNotIn("/isolated/", env["PATH"])

    def test_ci_infra_error_requires_missing_node_on_the_host(self):
        ci = runner.public_ci
        missing = "pytest failed (1)\nFileNotFoundError: [Errno 2] No such file or directory: 'node'"
        with mock.patch.object(ci.shutil, "which", return_value=None):
            self.assertTrue(ci.is_ci_infra_error(missing))
            self.assertFalse(ci.is_ci_infra_error(missing.replace("'node'", "'fixture'")))
        with mock.patch.object(ci.shutil, "which", return_value="/bin/node"):
            self.assertFalse(ci.is_ci_infra_error(missing))
            self.assertTrue(ci.is_ci_infra_error(ci.NO_PYTEST))
            self.assertFalse(ci.is_ci_infra_error("pytest failed (1)\nassert 'Public CI gate failed-closed' in output"))

    def test_top_level_contract_rejects_bad_candidate_and_accepts_revision(self):
        core = self.repo / "xiaor-cluster/router-core"
        (core / "tests").mkdir(parents=True)
        (core / "obsolete.py").write_text("obsolete = True\n")
        (core / "tests/manual.py").write_text("manual = True\n")
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/scan_secrets.py").write_text(
            "import subprocess\n"
            "files = subprocess.check_output(['git', 'ls-files'], text=True).splitlines()\n"
            "assert 'xiaor-cluster/router-core/instructions.md' in files\n"
            "assert 'xiaor-cluster/router-core/obsolete.py' not in files\n"
        )
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_xiaor_cluster_core.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "def test_candidate_contract():\n"
            "    core = Path('xiaor-cluster/router-core')\n"
            "    assert os.environ['XIAOR_SKIP_PUBLIC_CI_GATE'] == '1'\n"
            "    assert 'XIAOR_HOME' not in os.environ and 'XIAOR_CONFIG' not in os.environ\n"
            "    assert not (core / 'obsolete.py').exists()\n"
            "    assert (core / 'tests/manual.py').is_file()\n"
            "    assert not (core / 'persona.md').exists()\n"
            "    assert (core / 'instructions.md').read_text() == 'approved'\n"
        )
        self.commit_fixture()
        (self.candidate / "persona.md").write_text("private")
        rule = self.candidate / "instructions.md"
        rule.write_text("broken")
        bad = runner.test_candidate(self.candidate)
        self.assertFalse(bad["ok"], bad["output"])
        self.assertIn("Public Repo Full CI Contract Gate FAILED", bad["output"])
        self.assertIn("test_candidate_contract", bad["output"])
        self.assertIn("broken", bad["output"])
        rule.write_text("approved")
        good = runner.test_candidate(self.candidate)
        self.assertTrue(good["ok"], good["output"])
        self.assertIn("1 passed", good["output"])
        self.assertEqual(runner.git(self.repo, "status", "--porcelain"), b"")
        self.assertEqual(runner.git(self.repo, "worktree", "list", "--porcelain").count(b"worktree "), 1)

    def test_candidate_companion_cannot_depend_on_private_files(self):
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_xiaor_cluster_core.py").write_text("def test_public(): pass\n")
        self.commit_fixture()
        # This test passes in private staging. The public overlay omits persona.md.
        (self.candidate / "persona.md").write_text("private")
        (self.candidate / "tests").mkdir()
        companion = self.candidate / "tests/test_delivery.py"
        companion.write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class Delivery(unittest.TestCase):\n"
            "    def test_private_dependency(self):\n"
            "        self.assertTrue((Path(__file__).parents[1] / 'persona.md').is_file())\n"
        )
        result = runner.test_candidate(self.candidate)
        self.assertFalse(result["ok"], result["output"])
        self.assertIn("Public Repo Full CI Contract Gate FAILED", result["output"])
        self.assertIn("unittest failed", result["output"])
        self.assertIn("test_private_dependency", result["output"])
        self.assertFalse(runner.public_ci.is_ci_infra_error(result["output"]))
        self.assertEqual(runner.git(self.repo, "status", "--porcelain"), b"")

    def test_refresh_only_fast_forwards_clean_managed_checkout_before_contracts(self):
        self.commit_fixture()
        managed = self.evolve / "public-repo"
        self.evolve.mkdir(parents=True)
        runner.git(self.home, "clone", self.repo, managed)
        old = runner.git(managed, "rev-parse", "HEAD")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_xiaor_cluster_core.py").write_text("def test_updated(): pass\n")
        self.commit_fixture()

        os.environ["XIAOR_PUBLIC_CI_REPO"] = str(managed)
        runner._refresh_public_ci_repo(managed)
        self.assertEqual(runner.git(managed, "rev-parse", "HEAD"), old)
        del os.environ["XIAOR_PUBLIC_CI_REPO"]
        dirty = managed / "unfinished"
        dirty.touch()
        runner._refresh_public_ci_repo(managed)
        self.assertEqual(runner.git(managed, "rev-parse", "HEAD"), old)
        dirty.unlink()

        result = runner.verify_public_repo_ci(self.candidate)
        self.assertTrue(result["ok"] and not result["skipped"], result["output"])
        self.assertEqual(runner.git(managed, "rev-parse", "HEAD"), runner.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(runner.git(managed, "status", "--porcelain"), b"")

    def test_refresh_uses_deploy_proxy_and_keeps_local_head_on_fetch_timeout(self):
        del os.environ["XIAOR_PUBLIC_CI_REPO"]
        key = self.home / ".ssh/id_ed25519_xiaor_deploy"
        key.parent.mkdir()
        key.touch()
        with (
            mock.patch.object(runner.shutil, "which", return_value="/usr/bin/nc"),
            mock.patch.object(runner, "git", side_effect=[
                b"", b"origin-url\n", subprocess.TimeoutExpired("git fetch", 20),
            ]) as git,
        ):
            runner._refresh_public_ci_repo(self.repo)
        self.assertEqual(git.call_args.args, (self.repo, "fetch", "origin", "main"))
        self.assertEqual(git.call_args.kwargs["timeout"], 20)
        ssh = shlex.split(git.call_args.kwargs["env"]["GIT_SSH_COMMAND"])
        self.assertIn(str(key), ssh)
        self.assertIn("ProxyCommand=nc -X connect -x 127.0.0.1:7890 %h %p", ssh)

    def test_gate_skips_nested_runs_but_requires_pytest_and_contracts(self):
        self.commit_fixture()
        with mock.patch.object(runner, "_find_ci_python", return_value="") as find_python:
            with mock.patch.dict(os.environ, XIAOR_SKIP_PUBLIC_CI_GATE="1"):
                self.assertTrue(runner.verify_public_repo_ci(self.candidate)["skipped"])
            find_python.assert_not_called()
            result = runner.verify_public_repo_ci(self.candidate)
            self.assertFalse(result["ok"] or result["skipped"])
            self.assertIn("no Python interpreter with pytest", result["output"])
        result = runner.verify_public_repo_ci(self.candidate)
        self.assertFalse(result["ok"] or result["skipped"])
        self.assertIn("Public Repo Full CI Contract Gate FAILED", result["output"])
        self.assertIn("no cluster contract tests found", result["output"])
        self.assertTrue(runner.public_ci.is_ci_infra_error(result["output"]))


class GitHubAutoSyncTests(IsolatedHome):
    def _load_sync_mod(self):
        sync_path = ROOT / "xiaor-cluster/control-plane/xiaor-github-sync"
        loader = importlib.machinery.SourceFileLoader("xiaor_github_sync_test", str(sync_path))
        spec = importlib.util.spec_from_loader("xiaor_github_sync_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_auto_evolve_syncs_instructions_md_and_deletions_to_git_remote_and_patrol_flags_errors(self):
        mod = self._load_sync_mod()
        bare = self.home / "remote.git"
        local_clone = self.home / "public-repo"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(local_clone)], check=True, capture_output=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(local_clone), "config", k, v], check=True)
        rc = local_clone / "xiaor-cluster/router-core"
        rc.mkdir(parents=True)
        (rc / "instructions.md").write_text("old rule\n", encoding="utf-8")
        (rc / "obsolete_helper.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(local_clone), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(local_clone), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(local_clone), "push", "origin", "main"], check=True, capture_output=True)

        rel = self.router / "releases/auto1234"
        rel.mkdir(parents=True)
        (rel / "instructions.md").write_text("updated prompt rule\n", encoding="utf-8")
        (rel / "persona.md").write_text("private persona\n", encoding="utf-8")
        qdir = self.router / "evolve/public_queue"
        qdir.mkdir(parents=True)
        qitem = {
            "status": "pending",
            "auto_evolved": True,
            "sha": "auto1234",
            "proposal_id": "20261225-031500-prompt-rule",
            "proposal_title": "完善提示词与清理旧辅助模块",
            "day": "2026-12-25",
            "modules": ["instructions.md", "obsolete_helper.py", "persona.md"],
            "reviewed_engines": ["gemini-agy", "claude-api"],
            "tested_on": "center",
        }
        (qdir / "auto1234.json").write_text(json.dumps(qitem), encoding="utf-8")

        with mock.patch.dict(os.environ, {
            "XIAOR_PUBLIC_GIT_DIR": str(local_clone),
            "XIAOR_PUBLIC_GIT_NO_PROXY": "1",
        }):
            res = mod.sync_queue(self.home)
        self.assertTrue(res["ok"])
        self.assertEqual(res["processed"][0]["status"], "pushed")
        saved = json.loads((qdir / "auto1234.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "pushed")

        verify_clone = self.home / "verify-clone"
        subprocess.run(["git", "clone", str(bare), str(verify_clone)], check=True, capture_output=True)
        self.assertEqual(
            (verify_clone / "xiaor-cluster/router-core/instructions.md").read_text(encoding="utf-8"),
            "updated prompt rule\n",
        )
        self.assertFalse((verify_clone / "xiaor-cluster/router-core/obsolete_helper.py").exists())
        self.assertFalse((verify_clone / "xiaor-cluster/router-core/persona.md").exists())
        self.assertTrue(
            (verify_clone / "xiaor-cluster/evolve/auto-reports/2026-12-25-20261225-031500-prompt-rule.md").is_file()
        )

        # Verify patrol._check_public_sync_queue flags failed/blocked sync items
        (qdir / "failed99.json").write_text(json.dumps({
            "status": "pending", "auto_evolved": True, "sha": "failed99",
            "proposal_id": "20261225-err", "last_error": "ssh timeout",
        }), encoding="utf-8")
        with mock.patch.object(sys, "path", [str(ROUTER), *sys.path]):
            patrol_mod = importlib.import_module("patrol")
            issues = patrol_mod._check_public_sync_queue(self.home)
        self.assertTrue(any("20261225-err" in s and "ssh timeout" in s for s in issues), issues)

    def test_candidate_preflight_blocks_unused_imports_for_ci_safety(self):
        cand = self.home / "cand-lint"
        cand.mkdir()
        (cand / "router_core.py").write_text(
            "import glob\n"
            "from pathlib import Path\n"
            'print("pong", Path.cwd().name, "ok")\n',
            encoding="utf-8",
        )
        ruff_bin = runner._find_ruff_bin()
        self.assertTrue(ruff_bin, "ruff should be available in test environment")
        with mock.patch.dict(os.environ, XIAOR_ALLOW_LOCAL_STAGING="1"):
            bad = runner.test_candidate(cand)
        self.assertFalse(bad["ok"])
        self.assertIn("F401", bad["output"])

        (cand / "router_core.py").write_text(
            "from pathlib import Path\n"
            'print("pong", Path.cwd().name, "ok")\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, XIAOR_ALLOW_LOCAL_STAGING="1"):
            good = runner.test_candidate(cand)
        self.assertTrue(good["ok"], good["output"])


if __name__ == "__main__":
    unittest.main()
