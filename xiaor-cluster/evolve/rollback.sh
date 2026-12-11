#!/usr/bin/env bash
# The lock covers the pointer switch, service restart and deterministic replay.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
exec python3 -IB - "$here" "${XIAOR_HOME:-"$HOME/.xiaor"}" "$@" <<'PY'
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.parse
import urllib.request

here, home = Path(sys.argv[1]), Path(sys.argv[2]).expanduser().absolute()
sys.path.insert(0, str(here))
import release_mgr as rm

parser = argparse.ArgumentParser(description="Restore last known good router")
parser.add_argument("--reason")
parser.add_argument("--force", action="store_true")
parser.add_argument("--expected-sha", default=os.getenv("XIAOR_EXPECT_SHA"))
parser.add_argument("--expected-epoch", type=int, default=os.getenv("XIAOR_EXPECT_EPOCH"))
parser.add_argument("--skip-restart", action="store_true")
args = parser.parse_args(sys.argv[3:])
router = home / "router"
directory = router / "evolve"
directory.mkdir(parents=True, exist_ok=True)
lock = os.fdopen(os.open(directory / ".rollback.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("Rollback in progress")
    sys.exit(0)

progress = directory / "rollback_in_progress"
stamp = directory / "last_rollback.json"
reason = args.reason or "router service failure"
with rm.layout_lock(home):
    current = os.readlink(router / "current") if (router / "current").is_symlink() else ""
    lkg = os.readlink(router / "lkg") if (router / "lkg").is_symlink() else ""
    candidate = Path(current).name
    restored = Path(lkg).name
    observed = rm.get_observe(home)
    epoch = observed.get("deploy_epoch", 0)
    if ((args.expected_sha is not None and args.expected_sha != candidate)
            or (args.expected_epoch is not None and args.expected_epoch != epoch)
            or ("XIAOR_EXPECT_STARTED" in os.environ and (
                not observed.get("active") or observed["started_at"] != float(os.environ["XIAOR_EXPECT_STARTED"])))
            or ("XIAOR_EXPECT_IDLE_CURRENT" in os.environ and (
                observed.get("active") or current != os.environ["XIAOR_EXPECT_IDLE_CURRENT"]))):
        print("Rollback skipped: deployment superseded")
        sys.exit(0)
    if not restored or not (router / "lkg").is_dir():
        sys.exit("No valid last known good release")
    if progress.exists():
        # The previous process lost its flock before finishing. Resume its restart
        # and probe even if it already switched the symlink.
        job = json.loads(progress.read_text())
        if job["epoch"] != epoch or job["lkg"] != restored or candidate not in {job["candidate"], restored}:
            sys.exit("Pending rollback does not match deployment")
    elif current == lkg:
        # A repeated manual invocation can be debounced after a successful replay.
        # An explicit fault callback still records the first incident immediately.
        if not args.force and not args.reason and args.expected_sha is None and stamp.is_file():
            last = json.loads(stamp.read_text())
            if (last.get("restored") == restored and last.get("deploy_epoch") == epoch
                    and 0 <= time.time() - last["ts"] < 60):
                print("Rollback debounced")
                sys.exit(0)
        if (directory / "lkg_fault_notified").exists():
            print("Rollback debounced: LKG fault already notified")
            sys.exit(0)
        result = rm.rollback(home, reason=reason)
        if result.get("already_at_lkg"):
            rm.record_lkg_fault(home, restored, epoch, reason)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        sys.exit(0)
    else:
        job = {"epoch": epoch, "candidate": candidate, "lkg": restored, "reason": reason,
               "skip_restart": args.skip_restart or os.getenv("XIAOR_SKIP_SYSTEMCTL") == "1"}
        rm.atomic_write_json(progress, job)

    if candidate != restored:
        result = rm.rollback(home, reason=job["reason"], expected_epoch=epoch)
        print(json.dumps(result, ensure_ascii=False), flush=True)


def run(cmd, timeout):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              env={**os.environ, "XIAOR_HOME": str(home)})
    except (OSError, subprocess.TimeoutExpired):
        return None


service_errors = []
if not (job["skip_restart"] or args.skip_restart or os.getenv("XIAOR_SKIP_SYSTEMCTL") == "1"):
    for action, unit in (("restart", "fhy-router-wechat.service"), ("start", "fhy-router-watch.service")):
        task = run(["systemctl", "--user", action, unit], 30)
        if task is None or task.returncode:
            service_errors.append(f"{action} {unit} failed")
healthy = rm.run_ping(home, 30, expected_sha=restored)
summary = ", ".join([f"{restored}: /ping " + ("pong" if healthy else "failed"), *service_errors])
with rm.layout_lock(home):
    if healthy and not service_errors:
        rm.clear_lkg_fault(home)
        rm.append_alert(home, "info", "rollback", "回滚复测", summary)
    else:
        rm.record_lkg_fault(home, restored, epoch, summary)
    rm.atomic_write_json(stamp, {"ts": time.time(), "restored": restored, "deploy_epoch": epoch})
    rm.durable_unlink(progress)
print(summary)

# Same local bridge payload as alwayson._push_wechat. A redirected test home
# uses its own owner file and never discovers the operator's real WeChat account.
owner_root = Path.home() if home == Path.home() / ".xiaor" else home
owner_file = Path(os.getenv("XIAOR_WECHAT_OWNER_FILE") or owner_root / ".weclaw/router-owner.json")
try:
    owner = json.loads(owner_file.read_text())["User"]
    url = os.getenv("XIAOR_WECHAT_API", "http://localhost:18012/api/send")
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    if parts.scheme in {"http", "https"} and local:
        data = json.dumps({"to": owner, "text": f"小r 已回滚。{summary}"}, ensure_ascii=False).encode()
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=3):
            pass
except (OSError, KeyError, TypeError, ValueError):
    pass
PY
