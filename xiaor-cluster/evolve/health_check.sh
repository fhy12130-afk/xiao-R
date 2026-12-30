#!/usr/bin/env bash
# Deterministic observer. Only an active observation incurs service/log/ping I/O.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
home_dir=${XIAOR_HOME:-"$HOME/.xiaor"}
evolve_dir=$home_dir/router/evolve
if [[ $# == 0 && ! -e "$evolve_dir/observe.json" && ! -e "$evolve_dir/lkg_fault_notified" && ! -e "$evolve_dir/rollback_in_progress" ]]; then exit 0; fi
exec python3 -IB - "$here" "$home_dir" "$@" <<'PY'
import argparse
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

here, home = Path(sys.argv[1]), Path(sys.argv[2]).expanduser().absolute()
opts = argparse.ArgumentParser(description="Check router observation")
opts.add_argument("--force", action="store_true")
opts.add_argument("--no-rollback", action="store_true")
opts.add_argument("--json", action="store_true")
args = opts.parse_args(sys.argv[3:])
router = home / "router"
directory = router / "evolve"
observe_file = directory / "observe.json"
fault_file = directory / "lkg_fault_notified"
progress = directory / "rollback_in_progress"
rollback_script = os.getenv("XIAOR_ROLLBACK_SCRIPT") or str(here / "rollback.sh")


def report(status, **details):
    result = {"status": status, **details}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif status != "inactive":
        print(status, *details.get("failures", []))


def observation():
    try:
        return json.loads(observe_file.read_text())
    except FileNotFoundError:
        return {}


if not (args.force or fault_file.exists() or progress.exists()) and observation().get("active") is not True:
    report("inactive")
    sys.exit(0)

sys.path.insert(0, str(here))
import release_mgr as rm

directory.mkdir(parents=True, exist_ok=True)
lock = os.fdopen(os.open(directory / ".health.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+")
fcntl.flock(lock, fcntl.LOCK_EX)
with rm.layout_lock(home):
    obs = observation()
    previous_fault = fault_file.read_bytes() if fault_file.exists() else None
    pending = json.loads(progress.read_text()) if progress.exists() else None
    initial_current = os.readlink(router / "current") if (router / "current").is_symlink() else ""
active = obs.get("active") is True
epoch = obs.get("deploy_epoch", 0)
target_sha = Path(initial_current).name
if pending is not None:
    # A process crash drops its flock but leaves this marker. Resume the same
    # generation; a healthy concurrent rollback will simply hold .rollback.lock.
    if not args.no_rollback:
        resumed = subprocess.run([rollback_script, "--expected-epoch", str(epoch),
                                  "--expected-sha", target_sha], stdout=sys.stderr,
                                 env={**os.environ, "XIAOR_HOME": str(home)})
        if resumed.returncode:
            report("rollback_incomplete")
            sys.exit(1)
    report("rollback_in_progress")
    sys.exit(0)
if not active and not args.force and previous_fault is None:
    report("inactive")
    sys.exit(0)

policy = rm.load_policy(home)["observe"]
service = os.getenv("XIAOR_HEALTH_CHECK_SERVICE", "fhy-router-wechat.service")
now = time.time()
started = float(obs.get("started_at", 0)) if active else now - policy["heartbeat_max_age_seconds"]
failures = []


def run(cmd, timeout=10):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                                env={**os.environ, "XIAOR_HOME": str(home)})
        return result.returncode, result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def timestamp(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


if os.getenv("XIAOR_SKIP_SYSTEMCTL") != "1":
    if run(["systemctl", "--user", "is-active", service]) != (0, "active"):
        failures.append("service inactive: " + service)
    rc, count = run(["systemctl", "--user", "show", "-p", "NRestarts", "--value", service])
    if rc or not count.isdecimal():
        failures.append("NRestarts unavailable")
    elif active and int(count) - int(obs["initial_restarts"]) >= policy["max_restarts"]:
        failures.append("restart threshold reached (NRestarts=" + count + ")")

# Mirror xiaor_config.resolve_state_dir without importing the candidate.
def state_dir():
    if os.getenv("XIAOR_STATE_DIR"):
        return Path(os.environ["XIAOR_STATE_DIR"]).expanduser()
    shared = router / "state"
    legacy = router / "core/state"
    shared_db, legacy_db = shared / "router.sqlite", legacy / "router.sqlite"
    if shared_db.is_file():
        if not legacy_db.exists() or shared_db.samefile(legacy_db):
            return shared
        if legacy_db.is_file() and shared_db.stat().st_size and legacy_db.stat().st_size:
            raise ValueError("conflicting Router databases")
    return shared if (shared / ".state_ready").is_file() else legacy


awaiting_heartbeat = False
try:
    heartbeat = json.loads((state_dir() / "heartbeat.json").read_text())
    heartbeat_ts = timestamp(heartbeat["ts"])
    age = now - heartbeat_ts
    if not math.isfinite(age) or age > policy["heartbeat_max_age_seconds"] or age < -1:
        failures.append("heartbeat stale or invalid")
    elif active and heartbeat_ts < started:
        grace = policy.get("heartbeat_grace_seconds", policy["interval_seconds"])
        if now - started < grace and heartbeat.get("release") in {target_sha, obs.get("prev_lkg")}:
            awaiting_heartbeat = True
        else:
            failures.append("heartbeat predates this deployment")
    elif not target_sha or heartbeat.get("release") != target_sha:
        failures.append("heartbeat release mismatch")
except (ValueError, TypeError, KeyError, OSError, OverflowError):
    failures.append("heartbeat missing or invalid")

ping_ok = rm.run_ping(home, policy["ping_timeout_seconds"], expected_sha=target_sha)
streak = 0 if ping_ok else 1 + int(obs.get("consecutive_ping_fails", 0) if active else 0)
if streak >= policy["max_consecutive_ping_fails"]:
    failures.append(f"/ping failed {streak} consecutive checks")

# Native wechat.log uses JSON 'time'. A deployment offset also covers plain multiline
# tracebacks and pre-existing files with no timestamps.
def line_time(line):
    if line.startswith("{"):
        try:
            record = json.loads(line)
            return timestamp(record.get("time", record.get("ts")))
        except (ValueError, TypeError, AttributeError, OverflowError):
            pass
    match = re.match(r"\[?(\d{4}-\d\d-\d\d[ T][\d:.]+(?:Z|[+-]\d\d:\d\d)?)", line)
    if match:
        try:
            return timestamp(match[1])
        except ValueError:
            pass
    return None


def signals(line):
    return "Traceback" in line or "ERROR" in line


errors = 0
log = Path(os.getenv("XIAOR_LOG_FILE") or router / "logs/wechat.log")
try:
    with log.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if (active and stat.st_ino == obs.get("log_inode")
                and stat.st_size >= obs.get("log_offset", 0)):
            stream.seek(obs.get("log_offset", 0))
        recent = stat.st_mtime >= int(started)
        for raw in stream:
            line = raw.decode("utf-8", "replace")
            ts = line_time(line)
            if ts is not None:
                recent = ts >= int(started)
            errors += int(recent and signals(line))
except FileNotFoundError:
    pass
except OSError:
    failures.append("error log unreadable")

if not os.getenv("XIAOR_LOG_FILE") and os.getenv("XIAOR_SKIP_SYSTEMCTL") != "1":
    rc, journal = run(["journalctl", "--user", "-u", service, "--since", f"@{int(started)}",
                       "--no-pager", "-o", "cat"])
    if rc:
        failures.append("journal unavailable")
    else:
        errors += sum(map(signals, journal.splitlines()))
if errors >= policy["max_new_errors"]:
    failures.append(f"{errors} new error log lines")

expected = {"expected_sha": obs.get("sha"), "expected_started_at": obs.get("started_at")}
if active:
    with rm.layout_lock(home):
        current = observation()
        if not current.get("active") or any(current.get(k) != obs.get(k) for k in ("sha", "started_at", "deploy_epoch")):
            report("superseded")
            sys.exit(0)
        rm.update_observe(home, {"checks": int(obs.get("checks", 0)) + 1,
                                 "last_check_at": int(now), "consecutive_ping_fails": streak}, **expected)
        if not failures and not awaiting_heartbeat and ping_ok and not args.force and not args.no_rollback and now >= obs["deadline_at"]:
            promoted = rm.promote(home, **expected)
            explicit_sync = os.environ.get("XIAOR_GITHUB_SYNC_BIN", "").strip()
            sync_bin = Path(explicit_sync or (Path.home() / "opt/bin/xiaor-github-sync"))
            if (isinstance(promoted, dict) and promoted.get("auto_evolved")
                    and os.environ.get("XIAOR_DISABLE_GITHUB_SYNC") != "1"):
                started_unit = (
                    not explicit_sync
                    and os.environ.get("XIAOR_SKIP_SYSTEMCTL") != "1"
                    and run(["systemctl", "--user", "start", "--no-block", "fhy-github-sync.service"])[0] == 0
                )
                if not started_unit and sync_bin.is_file() and os.access(sync_bin, os.X_OK):
                    try:
                        subprocess.Popen(
                            [str(sync_bin), "--home", str(home), "--quiet"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                    except OSError:
                        pass
            report("promoted", sha=obs["sha"])
            sys.exit(0)
if failures:
    reason = ", ".join(failures)
    if not args.no_rollback and (active or previous_fault is None):
        env = {**os.environ, "XIAOR_HOME": str(home)}
        if not active:
            env["XIAOR_EXPECT_IDLE_CURRENT"] = initial_current
        if active:
            env.update(XIAOR_EXPECT_SHA=str(obs["sha"]), XIAOR_EXPECT_STARTED=str(obs["started_at"]))
        result = subprocess.run([rollback_script, "--reason", reason, "--expected-sha", target_sha,
                                 "--expected-epoch", str(epoch)], env=env, stdout=sys.stderr)
        if result.returncode:
            failures.append(f"rollback exited {result.returncode}")
    report("failed", failures=failures, consecutive_ping_fails=streak)
    sys.exit(1)
if previous_fault is not None and not active and ping_ok:
    with rm.layout_lock(home):
        if (rm.get_observe(home).get("deploy_epoch", 0) == epoch and fault_file.exists()
                and fault_file.read_bytes() == previous_fault and (router / "current").is_symlink()
                and os.readlink(router / "current") == initial_current):
            rm.clear_lkg_fault(home)
report("waiting_heartbeat" if awaiting_heartbeat else "healthy" if ping_ok else "ping_retry",
       consecutive_ping_fails=streak, new_errors=errors)
PY
