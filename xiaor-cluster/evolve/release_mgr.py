"""Local release store. All mutations serialize on a stable flock, outside releases."""
import argparse
import contextlib
import fcntl
import fnmatch
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from datetime import time as daytime
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_POLICY = Path(__file__).with_name("policy.default.json")
FLAGS = {"frozen": False, "frozen_at": "", "frozen_reason": "",
         "blind": False, "blind_at": "", "blind_reason": ""}
OBSERVE = {"active": False, "sha": "", "prev_lkg": "", "proposal_id": "",
           "modules": [], "started_at": 0, "deadline_at": 0, "consecutive_ping_fails": 0,
           "initial_restarts": 0, "checks": 0, "last_check_at": 0, "deploy_epoch": 0}
ALERT_KINDS = {"rollback", "health_fail", "review_pending", "circuit_open", "evolve_done", "codex_guard"}
HELD = threading.local()


def _home(home):
    return Path(home or os.environ.get("XIAOR_HOME") or "~/.xiaor").expanduser().resolve()


def _evolve(home):
    return _home(home) / "router/evolve"


def _json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


@contextlib.contextmanager
def _directory_lock(path, *, readonly=False):
    path = Path(path).resolve()
    if path in getattr(HELD, "paths", ()):
        yield
        return
    if not hasattr(HELD, "dirs"):
        HELD.dirs = set()
    if path in HELD.dirs:
        yield
        return
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
        HELD.dirs.add(path)
        try:
            yield
        finally:
            HELD.dirs.remove(path)
    finally:
        os.close(directory)


def _sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_unlink(path):
    path = Path(path)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _sync_directory(path.parent)


def _atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _directory_lock(path.parent):
        fd, tmp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            _sync_directory(path.parent)
        finally:
            Path(tmp).unlink(missing_ok=True)


def atomic_write_text(path, text):
    _atomic_bytes(path, text.encode("utf-8"))


def atomic_write_json(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def atomic_symlink(target_rel, link_path):
    if os.path.isabs(target_rel):
        raise ValueError("expected a relative link target")
    link = Path(link_path)
    with _directory_lock(link.parent):
        tmp = link.parent / (".link-" + secrets.token_hex(10))
        tmp.symlink_to(target_rel)
        try:
            os.replace(tmp, link)
            _sync_directory(link.parent)
        finally:
            tmp.unlink(missing_ok=True)


def validate_sha(sha):
    if not isinstance(sha, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}", sha):
        raise ValueError("invalid release identifier")
    return sha


def load_policy(home, *, strict_quotas=False):
    """Keep the observer and rollback independent of the publication quotas."""
    path = _home(home) / "router/protected/policy.json"
    for candidate in (path, path.with_name("policy.default.json"), DEFAULT_POLICY):
        try:
            policy = json.loads(candidate.read_text(encoding="utf-8"))
            quotas = policy.setdefault("quotas", {})
            if not isinstance(quotas, dict):
                if strict_quotas:
                    raise ValueError("quotas must be an object")
                quotas = policy["quotas"] = {}
            for name in ("max_proposals_per_night", "max_releases_per_night"):
                value = quotas.get(name)
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                if value is not None and type(value) is not int and strict_quotas:
                    raise ValueError(f"{name} must be an integer or null")
                quotas[name] = value if type(value) is int else 0
            quotas.setdefault("keep_releases", 10)
            review = policy.setdefault("review", {})
            review.setdefault("max_review_rounds", 3)
            review.setdefault("skill_codex_review", True)
            return policy
        except FileNotFoundError:
            continue
    raise FileNotFoundError("missing release policy")


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_id(prefix):
    return f"{prefix}-{time.time_ns()}-{secrets.token_hex(3)}"


def _raw_rows(path):
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                        row = None
                    elif path.name == "releases.jsonl":
                        if not isinstance(row.get("event"), str):
                            row = None
                        else:
                            datetime.fromisoformat(row["ts"])
                    elif not isinstance(row.get("acked"), bool):
                        row = None
                except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
                    row = None
                yield line, row
    except FileNotFoundError:
        return


def _rows(path):
    return [row for _, row in _raw_rows(path) if row is not None]


def read_audit(home, name="releases"):
    if name not in {"alerts", "releases"}:
        raise ValueError("unknown audit stream")
    with layout_lock(home):
        return _rows(_evolve(home) / (name + ".jsonl"))


def _line(row):
    return (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")


def _add_records(path, rows):
    records = list(_raw_rows(path))
    ids = {row["id"] for _, row in records if row is not None}
    added = b"".join(_line(row) for row in rows if row["id"] not in ids)
    if added:
        existing = b"".join(raw for raw, _ in records)
        separator = b"\n" if existing and not existing.endswith(b"\n") else b""
        _atomic_bytes(path, existing + separator + added)


def _event(name, **data):
    return dict(id=_record_id(name), ts=_stamp(), event=name, **data)


def _alert(level, kind, title, body):
    if level not in {"critical", "warning", "error", "info"} or kind not in ALERT_KINDS:
        raise ValueError("invalid alert level or kind")
    return {"id": _record_id("alrt"), "ts": _stamp(), "level": level, "kind": kind, "title": title,
            "body": body, "acked": False, "acked_at": ""}


def _release(router, sha):
    path = router / "releases" / validate_sha(sha)
    if (path.is_symlink() or not path.is_dir() or
            not (path / "state").is_symlink() or os.readlink(path / "state") != "../../state" or
            _json(path / ".release_meta.json", {}).get("sha") != sha):
        raise ValueError(f"invalid or missing release {sha}")
    return path


def _selected(router, name):
    link = router / name
    if not link.is_symlink():
        if link.exists():
            raise ValueError(f"{name} is not a release symlink")
        return ""
    target = os.readlink(link)
    sha = Path(target).name
    if target != f"releases/{sha}":
        raise ValueError(f"invalid {name} link")
    _release(router, sha)
    return sha


def _finish_transaction(evolve, txn):
    router = evolve.parent
    if "snapshot" in txn:
        name, sha = txn["snapshot"]
        if not re.fullmatch(r"\.release-[a-z0-9_]+", name):
            raise ValueError("invalid prepared release name")
        staged = router / "releases" / name
        final = router / "releases" / validate_sha(sha)
        if staged.exists():
            if os.path.lexists(final):
                raise ValueError("release identifier already exists")
            os.replace(staged, final)
            _sync_directory(final.parent)
        _release(router, sha)
    if txn.get("git_update"):
        _finish_git(router / "core-repo", txn["git_update"])
    if txn.get("legacy_backup"):
        suffix = txn["legacy_backup"]
        if Path(suffix).name != suffix or not suffix.startswith(".bak-"):
            raise ValueError("invalid backup suffix")
        core = router / "core"
        if core.is_dir() and not core.is_symlink():
            backup = router / ("core" + suffix)
            if os.path.lexists(backup):
                raise ValueError("backup already exists")
            os.rename(core, backup)
            _sync_directory(router)
    if txn.get("state_ready"):
        atomic_write_text(router / "state/.state_ready", "ready\n")
        durable_unlink(evolve / ".state_migration.json")
    # Wake the timer before swapping current. A later check replays the journal
    # if the publisher loses power between arming observation and swapping links.
    obs = txn.get("observe", {})
    if obs.get("active"):
        atomic_write_json(evolve / "observe.json", obs)
    for link, sha in txn.get("links", {}).items():
        if link not in {"current", "lkg"}:
            raise ValueError("invalid release transaction")
        _release(router, sha)
        atomic_symlink("releases/" + sha, router / link)
    if txn.get("core_compat"):
        atomic_symlink("current", router / "core")
    for key in ("observe", "circuit_breaker"):
        if key in txn and not (key == "observe" and obs.get("active")):
            atomic_write_json(evolve / (key + ".json"), txn[key])
    for name in ("alerts", "releases"):
        if name in txn:
            _add_records(evolve / (name + ".jsonl"), txn[name])
    if txn.get("clear_lkg_fault"):
        durable_unlink(evolve / "lkg_fault_notified")
    if "lkg_fault" in txn:
        atomic_write_json(evolve / "lkg_fault_notified", txn["lkg_fault"])
    durable_unlink(router / "releases/.transaction.json")


def _transaction(home, **txn):
    evolve = _evolve(home)
    atomic_write_json(evolve.parent / "releases/.transaction.json", txn)
    _finish_transaction(evolve, txn)


@contextlib.contextmanager
def layout_lock(home, *, readonly=False):
    """Recover an interrupted switch and serialize read/modify/write operations."""
    evolve = _evolve(home)
    if evolve in getattr(HELD, "paths", ()):
        yield
        return
    for directory in (evolve.parent, evolve, evolve.parent / "releases"):
        if directory.is_symlink():
            raise ValueError(f"unexpected directory symlink: {directory.name}")
    if not readonly:
        evolve.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY if readonly else os.O_CREAT | os.O_RDWR
    fd = os.open(evolve / ".evolve.lock", os.O_NOFOLLOW | flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
        # Older local owner controls lock only the directory inode. Acquire it
        # second so both generations serialize until every service is upgraded.
        with _directory_lock(evolve, readonly=readonly):
            if not hasattr(HELD, "paths"):
                HELD.paths = set()
            HELD.paths.add(evolve)
            try:
                txn = _json(evolve.parent / "releases/.transaction.json")
                if txn is not None:
                    if readonly:
                        raise ValueError("pending release transaction")
                    _finish_transaction(evolve, txn)
                yield
            finally:
                HELD.paths.remove(evolve)
    finally:
        os.close(fd)


def in_publish_window(policy, now_dt=None):
    window = policy["publish_window"]
    zone = ZoneInfo(window["timezone"])
    now = now_dt or datetime.now(zone)
    clock = (now.astimezone(zone) if now.tzinfo else now).time()
    start, end = (daytime.fromisoformat(window[key]) for key in ("start", "end"))
    return start <= clock < end if start <= end else clock >= start or clock < end


def count_releases_today(home):
    with layout_lock(home):
        policy = load_policy(home)
        zone = ZoneInfo(policy["publish_window"]["timezone"])
        today = datetime.now(zone).date()
        count = 0
        for row in _rows(_evolve(home) / "releases.jsonl"):
            if row["event"] == "deploy":
                try:
                    count += datetime.fromisoformat(row["ts"]).astimezone(zone).date() == today
                except (OSError, OverflowError, ValueError):
                    continue
        return count


def release_quota_reached(home, policy):
    limit = policy["quotas"].get("max_releases_per_night") or 0
    return limit > 0 and count_releases_today(home) >= limit


COMPANION_TEST_RE = re.compile(r"^tests/(?:__init__|test_[A-Za-z0-9_]+)\.py\Z")


def is_companion_test_path(module):
    return isinstance(module, str) and bool(COMPANION_TEST_RE.fullmatch(module))


def check_stage_allows_modules(policy, modules):
    stage = policy["stage"]
    if stage not in {"P3", "P4", "P5"} or not modules or isinstance(modules, str):
        return False
    allowed = policy["stages_allowed_modules"][stage]
    protected = {*policy["protected_paths"], "workers/evolver", "worker-roles/evolver", "router/evolve",
                 "router/state", "router/worktrees", ".config/opencode"}
    has_non_test = False
    for module in modules:
        if (not isinstance(module, str) or "\\" in module or any(ord(c) < 32 for c in module) or
                any(part in {"", ".", "..", ".git"} for part in module.split("/"))):
            return False
        relative = Path(module.removeprefix("xiaor-cluster/"))
        if any(Path(p) == name or Path(p) in name.parents
               for p in protected for name in (relative, Path("router") / relative)):
            return False
        if is_companion_test_path(module):
            continue
        has_non_test = True
        if "*" not in allowed and module not in allowed:
            return False
    return "*" in allowed or has_non_test


def get_flags(home):
    with layout_lock(home):
        return {**FLAGS, **_json(_evolve(home) / "flags.json", {})}


def set_flag(home, flag_name, value, reason=""):
    if flag_name not in {"frozen", "blind"} or type(value) is not bool:
        raise ValueError("expected a boolean frozen or blind flag")
    with layout_lock(home):
        flags = get_flags(home)
        flags[flag_name] = value
        flags[flag_name + "_at"] = _stamp() if value else ""
        flags[flag_name + "_reason"] = reason if value else ""
        atomic_write_json(_evolve(home) / "flags.json", flags)
        return flags


def get_observe(home):
    with layout_lock(home):
        return {**OBSERVE, **_json(_evolve(home) / "observe.json", {})}


def _require_observation(obs, expected_sha, expected_started_at):
    if expected_sha is None and expected_started_at is None:
        return
    if (not obs["active"] or (expected_sha is not None and obs["sha"] != expected_sha) or
            (expected_started_at is not None and obs["started_at"] != expected_started_at)):
        raise ValueError("observation changed")


def update_observe(home, updates, *, expected_sha=None, expected_started_at=None):
    with layout_lock(home):
        obs = get_observe(home)
        _require_observation(obs, expected_sha, expected_started_at)
        for key, value in updates.items():
            if key not in {"checks", "last_check_at", "consecutive_ping_fails", "initial_restarts", "deadline_at"}:
                raise ValueError(f"cannot update observation field {key}")
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid observation counter or time")
        obs.update(updates)
        atomic_write_json(_evolve(home) / "observe.json", obs)
        return obs


def append_alert(home, level, kind, title, body):
    with layout_lock(home):
        alert = _alert(level, kind, title, body)
        _add_records(_evolve(home) / "alerts.jsonl", [alert])
        return alert


def record_proposal_failure(home, proposal_id, reason):
    with layout_lock(home):
        record = _event("proposal_failed", proposal_id=proposal_id, reason=reason)
        record["id"] = "failure-" + proposal_id
        _add_records(_evolve(home) / "releases.jsonl", [record])
        return record


def list_alerts(home, unread_only=False, limit=50):
    with layout_lock(home):
        alerts = reversed(_rows(_evolve(home) / "alerts.jsonl"))
        return [row for row in alerts if not unread_only or not row["acked"]][:max(0, limit)]


def ack_alert(home, alert_id=None, ack_all=False):
    if not (alert_id or ack_all):
        raise ValueError("alert id or --all required")
    with layout_lock(home):
        path = _evolve(home) / "alerts.jsonl"
        rewritten = []
        count = 0
        for raw, row in _raw_rows(path):
            if row is not None and not row["acked"] and (ack_all or row["id"] == alert_id):
                row.update(acked=True, acked_at=_stamp())
                raw = _line(row)
                count += 1
            rewritten.append(raw)
        if count:
            _atomic_bytes(path, b"".join(rewritten))
        return {"acked": count}


def is_module_circuit_open(home, module):
    with layout_lock(home):
        data = _json(_evolve(home) / "circuit_breaker.json", {"modules": {}})
        entry = data["modules"].get(module, {})
        return bool(entry.get("frozen") and entry.get("frozen_until", 0) > time.time())


def get_status(home):
    with layout_lock(home):
        router = _home(home) / "router"
        return {"stage": load_policy(home)["stage"], "current": _selected(router, "current"),
                "lkg": _selected(router, "lkg"), "observe": get_observe(home), "flags": get_flags(home),
                "circuit_breaker": _json(router / "evolve/circuit_breaker.json", {"modules": {}})}


def _ignored(name, *, at_root=True):
    return ((at_root and name == "worktrees")
            or name in {"state", ".git", "__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", ".release_meta.json"}
            or fnmatch.fnmatchcase(name, "*.bak-*"))


def tree_ignore(root):
    """Share copytree's exclusion rules across snapshots, staging and review."""
    root = Path(root)

    def ignore(directory, names):
        at_root = Path(directory) == root
        return {name for name in names if _ignored(name, at_root=at_root)}

    return ignore


def _file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def _tree_entries(directory):
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("expected a release tree")
    entries = {}
    def visit(parent):
        for path in parent.iterdir():
            if _ignored(path.name, at_root=parent == root):
                continue
            name = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                value = b"L" + os.fsencode(os.readlink(path))
            elif stat.S_ISDIR(mode):
                value = b"D"
                visit(path)
            elif stat.S_ISREG(mode):
                # Normalize executable bit to Git's POSIX semantics (owner +x vs non-exec)
                # so sealed 0o500 releases match 0o755 exports from git ls-tree.
                exec_bits = 0o111 if (mode & 0o100) else 0
                value = b"F" + bytes([exec_bits]) + _file_digest(path)
            else:
                raise ValueError(f"unsupported entry in release tree: {name}")
            entries[name] = value
    visit(root)
    return entries


def _tree_digest(entries):
    digest = hashlib.sha256()
    for name, value in sorted(entries.items()):
        for field in (os.fsencode(name), value):
            digest.update(len(field).to_bytes(8, "big"))
            digest.update(field)
    return digest.hexdigest()


def compute_tree_sha256(directory):
    """Hash relative names, file contents, executable modes and symlink targets."""
    return _tree_digest(_tree_entries(directory))


def verify_review_decision(home, path, tree_sha256, *, kind="code", proposal_id=None):
    if not path:
        raise ValueError("review decision required")
    path = Path(path).expanduser().absolute()
    root = _evolve(home) / "reviews"
    if (root.resolve() != root or path.parent.parent.resolve() != root or path.name != "decision.json"
            or path.parent.name in {"", ".", ".."} or path.parent.is_symlink() or path.is_symlink()
            or (proposal_id and path.parent.name != proposal_id)):
        raise ValueError("invalid review decision path")
    data = _json(root / path.parent.name / "decision.json")
    if (not isinstance(data, dict) or data.get("kind", "code") != kind
            or data.get("id", path.parent.name) != path.parent.name):
        raise ValueError("invalid review decision")
    if (data.get("verdict") != "approved" or data.get("publishable", True) is not True or
            data.get("decision", "approved") != "approved" or data.get("mock") is not False or
            data.get("simulated", False) is not False):
        raise ValueError("release requires an approved, non-mock review")
    if data.get("tree_sha256") != tree_sha256:
        raise ValueError("review tree_sha256 mismatch")
    engines = data.get("reviewed_engines")
    valid_engines = {
        ("gemini-agy", "agy-claude"),
        ("gemini-agy", "claude-api"),
    }
    if kind == "skill":
        valid_engines.update({
            ("gemini-agy", "agy-claude", "codex-sub"),
            ("gemini-agy", "claude-api", "codex-sub"),
        })
    if not isinstance(engines, list) or tuple(engines) not in valid_engines:
        raise ValueError("invalid review engines")
    if not isinstance(data.get("tested_on"), str) or not re.fullmatch(r"[\w.@-]{1,255}", data["tested_on"]):
        raise ValueError("review is missing a valid test host")
    return data


def _remove_snapshot(path):
    # Release directories are sealed against accidental in-place modification.
    for root, _, _ in os.walk(path):
        directory = Path(root)
        directory.chmod(directory.stat().st_mode | 0o700)
    shutil.rmtree(path)


def _snapshot(router, source, sha, proposal_id, modules, verify=None):
    source = Path(source).resolve(strict=True)
    if not source.is_dir() or (router / "releases").is_relative_to(source):
        raise ValueError("invalid source directory")
    final = router / "releases" / validate_sha(sha)
    if os.path.lexists(final):
        raise ValueError("release identifier already exists")
    temp = Path(tempfile.mkdtemp(prefix=".release-", dir=final.parent))
    try:
        ignore = tree_ignore(source)
        # copytree would also copy the source root's permissions/ACL onto temp.
        # Keep the mkdtemp root private until every reviewed file is sealed.
        for entry in source.iterdir():
            if _ignored(entry.name):
                continue
            copied = temp / entry.name
            if not entry.is_symlink() and entry.is_dir():
                shutil.copytree(entry, copied, symlinks=True, ignore=ignore)
            else:
                shutil.copy2(entry, copied, follow_symlinks=False)
        for path in temp.rglob("*"):
            if path.is_symlink() and (os.path.isabs(os.readlink(path)) or not path.resolve(strict=True).is_relative_to(temp)):
                raise ValueError(f"unsafe release symlink: {path.relative_to(temp)}")
        atomic_symlink("../../state", temp / "state")
        meta = {"sha": sha, "ts": _stamp(), "proposal_id": proposal_id, "modules": modules,
                "deploy_epoch": 0, "reviewed_engines": [], "tested_on": ""}
        if verify:
            meta.update(verify(temp))
        atomic_write_json(temp / ".release_meta.json", meta)
        (temp / ".release_meta.json").chmod(0o444)
        for directory, _, files in os.walk(temp, topdown=False):
            directory = Path(directory)
            for name in files:
                path = directory / name
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode & 0o555)
                    with path.open("rb") as persisted:
                        os.fsync(persisted.fileno())
            mode = source.stat().st_mode if directory == temp else directory.stat().st_mode
            directory.chmod(mode & 0o555)
            _sync_directory(directory)
        _sync_directory(temp.parent)
        return temp
    except BaseException:
        _remove_snapshot(temp)
        raise


def _git(repo, *args, env=None, check=True, cwd=None):
    identity = {"GIT_AUTHOR_NAME": "Xiaor evolver", "GIT_AUTHOR_EMAIL": "evolver@localhost",
                "GIT_COMMITTER_NAME": "Xiaor evolver", "GIT_COMMITTER_EMAIL": "evolver@localhost",
                "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                           "--git-dir", str(repo / ".git"), "--work-tree", str(cwd or repo), *args],
                          cwd=cwd or repo, env={**os.environ, **identity, **(env or {})},
                          text=True, capture_output=True, check=check)


def _finish_git(repo, update):
    old, new = update
    head = _git(repo, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
    if head == new:
        return
    if head != old:
        raise ValueError("internal repository HEAD changed during release")
    if _git(repo, "write-tree").stdout.strip() != _git(repo, "rev-parse", new + "^{tree}").stdout.strip():
        revisions = [old, new] if old else [new]
        _git(repo, "read-tree", "-m", "-u", *revisions)
    _git(repo, "update-ref", "HEAD", new, old)


def _prepare_commit(router, release, proposal_id, *, baseline=False):
    repo = router / "core-repo"
    if not repo.is_dir():
        return None
    if repo.is_symlink() or not (repo / ".git").is_dir():
        raise ValueError("invalid internal repository")
    # Build an index against the exact deployed files. Never stage the operator's checkout.
    with tempfile.TemporaryDirectory(prefix="evolve-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        old = _git(repo, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
        excludes = [":(exclude)state", ":(exclude).release_meta.json", ":(exclude).ruff_cache",
                    ":(exclude).pytest_cache", ":(exclude).mypy_cache", ":(top,exclude)worktrees"]
        # A new index ensures legacy tracked state and other excluded files do
        # not leak into future worktrees. Mirror exactly what was deployed.
        _git(repo, "add", "-f", "-A", "--", ".", *excludes, cwd=release, env=env)
        tree = _git(repo, "write-tree", cwd=release, env=env).stdout.strip()
        if old and tree == _git(repo, "rev-parse", old + "^{tree}").stdout.strip():
            return [old, old]
        if _git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise ValueError("internal repository contains pending tracked changes")
        parent = ["-p", old] if old else []
        meta = _json(release / ".release_meta.json")
        reviewed_by = ", ".join(meta.get("reviewed_engines", [])) or "unreviewed-manual"
        message = (f"Promote Xiaor release {release.name}\n\nXiaor-Evolve: {proposal_id or release.name}\n"
                   f"Reviewed-by: {reviewed_by}\nTested-on: {meta.get('tested_on') or 'unreviewed-manual'}")
        if baseline:
            message = "Initialize Xiaor release " + meta["sha"]
        commit = _git(repo, "commit-tree", tree, *parent, "-m", message).stdout.strip()
        # read-tree -u refuses overwriting conflicting untracked work in the checkout.
        revisions = [old, commit] if old else [commit]
        _git(repo, "read-tree", "-n", "-m", "-u", *revisions)
        return [old, commit]


def _ensure_repo(router, source):
    repo = router / "core-repo"
    if repo.exists():
        if repo.is_symlink() or not (repo / ".git").is_dir():
            raise ValueError("existing core-repo is not a git repository")
        if (repo / "worktrees").is_symlink():
            raise ValueError("unexpected worktrees symlink")
        (repo / "worktrees").mkdir(exist_ok=True)
        return
    temp = Path(tempfile.mkdtemp(prefix=".repo-", dir=router))
    try:
        if (source / ".git").exists():
            args = ["clone", "--no-hardlinks", "--", str(source), str(temp)]
        else:
            args = ["init", str(temp)]
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args],
                       capture_output=True, check=True)
        (temp / "worktrees").mkdir(exist_ok=True)
        os.replace(temp, repo)
        _sync_directory(router)
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def _database_signature(root, name="router.sqlite"):
    path = root / name
    if path.is_symlink():
        raise ValueError("unexpected symlink in SQLite state")
    if path.is_file() and path.stat().st_size:
        return _file_digest(path)
    return None


def _migration_record(source, copied):
    def identity(path):
        status = path.stat()
        return [status.st_dev, status.st_ino]
    return {"source": identity(source), "target": identity(copied), "sha256": _file_digest(copied).hex()}


def _copy_state(source, dest, replace, *, database_intent=None):
    # Install the SQLite file last, so an interrupted first migration retries the full copy.
    for entry in sorted(source.iterdir(), key=lambda path: path.name == "router.sqlite"):
        if entry.name == ".state_ready":
            continue
        target = dest / entry.name
        if entry.is_dir() and not entry.is_symlink():
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise ValueError(f"incompatible state directory: {entry.name}")
            fresh = not target.exists()
            target.mkdir(exist_ok=True)
            _copy_state(entry, target, replace)
            if fresh:
                shutil.copystat(entry, target)
            continue
        if not replace and os.path.lexists(target):
            continue
        with tempfile.TemporaryDirectory(dir=dest, prefix=".migrate-") as tmp:
            stage = Path(tmp) / "entry"
            shutil.copy2(entry, stage, follow_symlinks=False)
            if not entry.is_symlink():
                if not stage.is_file() or _file_digest(stage) != _file_digest(entry):
                    raise ValueError("legacy state changed during migration")
                with stage.open("rb") as copied:
                    os.fsync(copied.fileno())
            if entry.name == "router.sqlite" and database_intent is not None:
                # The inode survives os.replace. This distinguishes our installed
                # copy after a crash from a second, independently managed database.
                atomic_write_json(database_intent, _migration_record(entry, stage))
            os.replace(stage, target)
            _sync_directory(dest)


def _migrate_state(source, dest):
    if not source.exists() or source.resolve() == dest.resolve():
        return
    if source.is_symlink() or not source.is_dir():
        raise ValueError("legacy state must be a directory")
    old = _database_signature(source)
    existing = _database_signature(dest)
    intent = dest.parent / "evolve/.state_migration.json"
    if old and existing:
        source_db, target_db = source / "router.sqlite", dest / "router.sqlite"
        same_file = os.path.samefile(source_db, target_db)
        resumed = _json(intent) == _migration_record(source_db, target_db)
        journals_match = all(_database_signature(source, file) == _database_signature(dest, file)
                             for file in ("router.sqlite-wal", "router.sqlite-journal"))
        if old != existing or not (same_file or resumed) or not journals_match:
            raise ValueError("conflicting nonempty SQLite state databases; reconcile them before migration")
    _copy_state(source, dest, replace=existing is None, database_intent=intent)
    if old and _database_signature(dest) != old:
        raise ValueError("SQLite state was not migrated in full")


def init_layout(home, source_dir=None, sha=None, backup_suffix=".bak-20261211-evolve"):
    router = _home(home) / "router"
    if not backup_suffix.startswith(".bak-") or Path(backup_suffix).name != backup_suffix:
        raise ValueError("invalid backup suffix")
    if sha is not None:
        validate_sha(sha)
    with layout_lock(home):
        new_state = not (router / "state").exists()
        for name in ("releases", "state", "protected", "person", "skills", "skills/_draft",
                     "evolve/inbox", "evolve/plans", "evolve/reviews"):
            path = router / name
            if path.is_symlink():
                raise ValueError(f"unexpected directory symlink: {name}")
            path.mkdir(parents=True, exist_ok=True)
        for name, default in (("flags", FLAGS), ("observe", OBSERVE), ("circuit_breaker", {"modules": {}})):
            path = router / "evolve" / (name + ".json")
            if not path.exists():
                atomic_write_json(path, default)
        for name in ("alerts", "releases"):
            path = router / "evolve" / (name + ".jsonl")
            if not path.exists():
                atomic_write_text(path, "")
        core = router / "core"
        backup = router / ("core" + backup_suffix)
        legacy = core.is_dir() and not core.is_symlink()
        if core.is_symlink() and os.readlink(core) != "current":
            raise ValueError("unexpected legacy core symlink")
        if core.exists() and not core.is_dir() and not core.is_symlink():
            raise ValueError("unexpected legacy core file")
        if legacy and os.path.lexists(backup):
            # Keep the previous migration backup and the real directory being replaced.
            backup_suffix += "-" + secrets.token_hex(6)
        current = _selected(router, "current")
        if current and not legacy:
            if not _selected(router, "lkg"):
                raise ValueError("missing last known good release")
            if not core.is_symlink():
                atomic_symlink("current", core)
            ready = router / "state/.state_ready"
            if not ready.exists():
                if backup.is_dir() and not _database_signature(router / "state"):
                    _migrate_state(backup / "state", router / "state")
                atomic_write_text(ready, "ready\n")
                durable_unlink(router / "evolve/.state_migration.json")
            return get_status(home)
        src = Path(source_dir).resolve(strict=True) if source_dir else core if legacy else backup
        if not src.exists() and not source_dir:
            return get_status(home)
        if not src.is_dir() or src.is_symlink():
            raise ValueError("invalid baseline source")
        if legacy or src == backup:
            legacy_state = (core if legacy else backup) / "state"
            state = router / "state"
            _migrate_state(legacy_state, state)
            if new_state and legacy_state.is_dir() and not legacy_state.is_symlink():
                shutil.copystat(legacy_state, state)
        if sha is None:
            head = subprocess.run(["git", "-C", str(src), "rev-parse", "--short=12", "HEAD"],
                                  capture_output=True, text=True, check=False) if (src / ".git").exists() else None
            sha = head.stdout.strip() if head and head.returncode == 0 else _record_id("baseline")
        _ensure_repo(router, core if legacy and (core / ".git").exists() else src)
        release = _snapshot(router, src, sha, "", [])
        try:
            git_update = _prepare_commit(router, release, "", baseline=True)
        except Exception:
            _remove_snapshot(release)
            raise
        # All potentially slow operations finish before moving the live directory.
        _transaction(home, links={"lkg": sha, "current": sha}, core_compat=True, state_ready=True,
                     snapshot=[release.name, sha], git_update=git_update, legacy_backup=backup_suffix if legacy else "",
                     releases=[_event("init", sha=sha)])
        return get_status(home)


def valid_ping_reply(output, expected_sha=None, stderr=""):
    if re.search(r"ERROR|Traceback", output + "\n" + stderr, re.IGNORECASE):
        return False
    lines = output.splitlines()
    match = re.fullmatch(r"pong\s+(\S+)\s+(\S+)", lines[-1]) if lines else None
    return bool(match and (expected_sha is None or match.group(1) == expected_sha))


def run_ping(home, timeout=30, expected_sha=None):
    """Run the deterministic probe with a deadline for its entire process group."""
    home = _home(home)
    override = os.getenv("XIAOR_PING_CMD")
    command = (["/bin/bash", "-c", override] if override else
               [sys.executable, str(home / "router/core/router_core.py"), "cmd", "/ping"])
    try:
        # The live /ping handler writes a heartbeat. Its own synthetic event must
        # never refresh the service heartbeat used by the independent age check.
        with tempfile.TemporaryDirectory(prefix="xiaor-ping-") as scratch, subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", start_new_session=True,
            env={**os.environ, "XIAOR_HOME": str(home), "XIAOR_STATE_DIR": scratch},
        ) as probe:
            try:
                output, errors = probe.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(probe.pid, signal.SIGKILL)
                probe.communicate()
                return False
            return probe.returncode == 0 and valid_ping_reply(output, expected_sha, errors)
    except OSError:
        return False


def _restart_count():
    if os.environ.get("XIAOR_SKIP_SYSTEMCTL") != "1":
        try:
            res = subprocess.run(["systemctl", "--user", "show", "-p", "NRestarts", "--value",
                                  os.environ.get("XIAOR_HEALTH_CHECK_SERVICE", "fhy-router-wechat.service")],
                                 text=True, capture_output=True, timeout=5, check=True)
            return int(res.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return 0


def _prune(router, keep, protected):
    releases = sorted((p for p in (router / "releases").iterdir()
                       if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
                       and (p / ".release_meta.json").is_file()),
                      key=lambda p: (p / ".release_meta.json").stat().st_mtime_ns, reverse=True)
    for path in releases[max(0, keep):]:
        if path.name not in protected:
            _remove_snapshot(path)


def deploy(home, source_dir, sha, proposal_id="", modules=None, observe_minutes=None,
           allow_outside_window=False, bypass_freeze=False, review_decision_path=None, allow_unreviewed=False):
    validate_sha(sha)
    if not isinstance(proposal_id, str) or any(c in proposal_id for c in "\n\r\0"):
        raise ValueError("invalid proposal identifier")
    if type(allow_unreviewed) is not bool:
        raise ValueError("allow_unreviewed must be boolean")
    modules = _modules(modules)
    router = _home(home) / "router"
    with layout_lock(home):
        policy = load_policy(home, strict_quotas=True)
        current, lkg = (_selected(router, name) for name in ("current", "lkg"))
        if os.path.lexists(_evolve(home) / "rollback_in_progress"):
            raise ValueError("rollback in progress")
        previous = get_observe(home)
        if not lkg or current != lkg or previous["active"]:
            raise ValueError("deploy requires an initialized, stable baseline")
        if not bypass_freeze:
            if get_flags(home)["frozen"] or any(is_module_circuit_open(home, mod) for mod in modules):
                raise ValueError("release or module is frozen")
            if not allow_outside_window and not in_publish_window(policy):
                raise ValueError("outside publish window")
            if release_quota_reached(home, policy):
                raise ValueError("daily release quota reached")
        minutes = policy["observe"]["duration_minutes"] if observe_minutes is None else observe_minutes
        if type(minutes) not in (int, float) or not math.isfinite(minutes) or minutes < 0:
            raise ValueError("invalid observation duration")
        restarts = _restart_count()
        log = Path(os.environ.get("XIAOR_LOG_FILE") or router / "logs/wechat.log")
        try:
            stat = log.stat()
            inode, offset = stat.st_ino, stat.st_size
        except FileNotFoundError:
            inode, offset = 0, 0
        epoch = previous["deploy_epoch"] + 1

        def verify(staged):
            before = _tree_entries(_release(router, lkg))
            after = _tree_entries(staged)
            changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
            digest = _tree_digest(after)
            stage_checked = [
                path for path in changed
                if not (
                    path == "tests"
                    and before.get(path) in (None, b"D")
                    and after.get(path) in (None, b"D")
                    and any(is_companion_test_path(c) for c in changed)
                )
            ]
            if not allow_unreviewed and not check_stage_allows_modules(policy, stage_checked):
                raise ValueError("stage policy rejects actual changed paths")
            if not bypass_freeze and any(is_module_circuit_open(home, path) for path in changed):
                raise ValueError("module is frozen")
            decision = {}
            if review_decision_path or not allow_unreviewed:
                decision = verify_review_decision(home, review_decision_path, digest, proposal_id=proposal_id)
            return {"tree_sha256": digest, "deploy_epoch": epoch, "actual_changed_paths": changed,
                    "modules": changed if decision or not modules else modules,
                    "reviewed_engines": decision.get("reviewed_engines", []),
                    "tested_on": decision.get("tested_on", ""), "review_id": decision.get("id", "")}

        staged = _snapshot(router, source_dir, sha, proposal_id, modules, verify)
        meta = _json(staged / ".release_meta.json")
        modules = meta["modules"]
        now = time.time()
        obs = dict(OBSERVE, active=True, sha=sha, prev_lkg=lkg, proposal_id=proposal_id, modules=modules,
                   started_at=now, deadline_at=now + minutes * 60, initial_restarts=restarts,
                   log_inode=inode, log_offset=offset, deploy_epoch=epoch)
        _transaction(home, clear_lkg_fault=True, snapshot=[staged.name, sha], links={"current": sha}, observe=obs,
                     releases=[_event("deploy", sha=sha, lkg=lkg, proposal_id=proposal_id, modules=modules,
                                      deploy_epoch=epoch, tree_sha256=meta["tree_sha256"],
                                      reviewed_engines=meta["reviewed_engines"], tested_on=meta["tested_on"])])
        _prune(router, policy["quotas"]["keep_releases"], {sha, lkg, obs["prev_lkg"]})
        return obs


def _modules(modules):
    if modules is None:
        return []
    if isinstance(modules, str) or not all(isinstance(m, str) and m for m in modules):
        raise ValueError("modules must be a sequence of module names")
    return list(dict.fromkeys(modules))


def clear_lkg_fault(home):
    with layout_lock(home):
        durable_unlink(_evolve(home) / "lkg_fault_notified")


def record_lkg_fault(home, sha, epoch, reason):
    with layout_lock(home):
        router = _home(home) / "router"
        if (_selected(router, "current") != sha or _selected(router, "lkg") != sha
                or get_observe(home)["deploy_epoch"] != epoch):
            return False
        marker = {"sha": sha, "deploy_epoch": epoch}
        if _json(_evolve(home) / "lkg_fault_notified") == marker:
            return False
        alert = _alert("critical", "health_fail", "Last known good release failed health check",
                       f"{sha} (deployment {epoch}): {reason}")
        _transaction(home, lkg_fault=marker, alerts=[alert])
        return True


def rollback(home, reason="", modules=None, force=False, *, expected_sha=None, expected_epoch=None,
             expected_started_at=None):
    router = _home(home) / "router"
    with layout_lock(home):
        lkg = _selected(router, "lkg")
        if not lkg:
            raise ValueError("no last known good release")
        try:
            current = _selected(router, "current")
        except ValueError:
            if not (router / "current").is_symlink():
                raise
            # A broken release can be restored, but a stale caller still has to
            # match the actual pointer. Never substitute a previous observation.
            target = os.readlink(router / "current")
            current = Path(target).name if target == "releases/" + Path(target).name else ""
        obs = get_observe(home)
        if ((expected_sha is not None and expected_sha != current) or
                (expected_epoch is not None and expected_epoch != obs["deploy_epoch"])):
            raise ValueError("rollback release or deploy epoch changed")
        _require_observation(obs, None, expected_started_at)
        if current == lkg and not force:
            record = _event("already_at_lkg", already_at_lkg=True, sha=lkg, reason=reason)
            _transaction(home, observe=dict(obs, active=False), releases=[record])
            return record
        modules = _modules(modules if modules is not None else obs["modules"] if obs["active"] else [])
        breaker = _json(router / "evolve/circuit_breaker.json", {"modules": {}})
        policy = load_policy(home)["circuit_breaker"]
        window = policy["window_days"] * 86400
        now = time.time()
        alerts = []
        for name in set(breaker["modules"]).union(modules):
            entry = breaker["modules"].setdefault(name, {"rollbacks": [], "frozen_until": 0, "frozen": False})
            hits = [t for t in entry["rollbacks"] if t > now - window]
            was_open = entry["frozen"] and entry["frozen_until"] > now
            if name in modules:
                hits.append(now)
            limit = policy["max_rollbacks_per_module"]
            opened = len(hits) >= limit
            entry.update(rollbacks=hits, frozen=opened, frozen_until=hits[-limit] + window if opened else 0)
            if opened and not was_open:
                alerts.append(_alert("warning", "circuit_open", "Module circuit opened", name))
        record = _event("rollback", sha=current or obs["sha"], lkg=lkg, proposal_id=obs["proposal_id"],
                        reason=reason, modules=modules, deploy_epoch=obs["deploy_epoch"])
        alerts.append(_alert("critical", "rollback", "Router rolled back", f"{current} -> {lkg}. {reason}"))
        _transaction(home, links={"current": lkg}, observe=dict(obs, active=False), circuit_breaker=breaker,
                     releases=[record], alerts=alerts)
        return record


def is_autonomous_evolve(proposal_id):
    pid = str(proposal_id or "").strip()
    return bool(pid) and not pid.startswith("manual-")


def _proposal_title(home, proposal_id):
    if not proposal_id:
        return ""
    for folder in ("inbox", "inbox_archive"):
        p = _evolve(home) / folder / f"{proposal_id}.md"
        if p.is_file() and not p.is_symlink():
            try:
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    m = re.match(r'^title\s*:\s*"?(.+?)"?\s*$', line.strip())
                    if m:
                        return m.group(1).strip()
                    if line.startswith("# "):
                        return line[2:].strip()
            except OSError:
                pass
    return str(proposal_id)


def _write_auto_evolve_artifacts(home, current, obs, meta, commit):
    """Write a clear '小r自主迭代' report and queue a sanitized GitHub public-repo sync item."""
    evolve = _evolve(home)
    pid = str(obs.get("proposal_id") or current)
    title = _proposal_title(home, pid)
    day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    engines = meta.get("reviewed_engines") or []
    tested_on = meta.get("tested_on") or ""
    modules = list(obs.get("modules") or [])
    report_name = f"auto-evolve-{day}-{pid}.md"
    reports_dir = evolve / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_text = "\n".join([
        f"# 【小r自主迭代】{title}",
        "",
        "> 🤖 **自主迭代声明**：本次变更、测试与提交报告均由 **小r（Xiao-R）自迭代闭环（`evolver` + 独立双审 + 30 分钟生产健康观测）** 自主完成，非人工手写。",
        "",
        "- **迭代来源**：小r 自主迭代（`auto_evolved: true`）",
        f"- **日期**：{day}",
        f"- **提案 ID**：`{pid}`",
        f"- **发布版本 SHA**：`{current}`",
        f"- **内部基线提交**：`{commit or ''}`",
        f"- **涉及文件**：{', '.join(f'`{m}`' for m in modules) if modules else '无'}",
        f"- **独立复核引擎**：{', '.join(engines) if engines else '人工核准'}",
        f"- **沙箱验证主机**：`{tested_on or 'unknown'}`",
        "- **健康观测结论**：已通过观测并正式晋升为 `lkg`（稳定基线）",
        "",
    ])
    atomic_write_text(reports_dir / report_name, report_text)
    queue_dir = evolve / "public_queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    queue_item = {
        "status": "pending",
        "auto_evolved": True,
        "sha": current,
        "proposal_id": pid,
        "proposal_title": title,
        "day": day,
        "modules": modules,
        "reviewed_engines": engines,
        "tested_on": tested_on,
        "commit": commit or "",
        "report_name": report_name,
        "created_at": _stamp(),
    }
    atomic_write_json(queue_dir / f"{current}.json", queue_item)
    return report_name


def _trigger_github_sync_async(home):
    if os.environ.get("XIAOR_DISABLE_GITHUB_SYNC") == "1":
        return
    explicit = os.environ.get("XIAOR_GITHUB_SYNC_BIN", "").strip()
    if explicit:
        sync_bin = Path(explicit)
    elif _home(home).resolve() == Path("/data/agents"):
        if os.environ.get("XIAOR_SKIP_SYSTEMCTL") != "1" and shutil.which("systemctl"):
            res = subprocess.run(
                ["systemctl", "--user", "start", "--no-block", "fhy-github-sync.service"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=False,
            )
            if res.returncode == 0:
                return
        sync_bin = Path.home() / "opt/bin/xiaor-github-sync"
    else:
        return
    if sync_bin.is_file() and os.access(sync_bin, os.X_OK):
        with contextlib.suppress(OSError):
            subprocess.Popen(
                [str(sync_bin), "--home", str(_home(home)), "--quiet"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )


def promote(home, review_meta=None, *, expected_sha=None, expected_started_at=None):
    router = _home(home) / "router"
    with layout_lock(home):
        obs = get_observe(home)
        _require_observation(obs, expected_sha, expected_started_at)
        current = _selected(router, "current")
        if not current:
            raise ValueError("no current release")
        if current == _selected(router, "lkg") and not obs["active"]:
            return {"already_at_lkg": True, "sha": current}
        if not obs["active"] or obs["sha"] != current:
            raise ValueError("current release differs from observation")
        release = _release(router, current)
        meta = _json(release / ".release_meta.json")
        git_update = _prepare_commit(router, release, meta["proposal_id"])
        commit = git_update[1] if git_update else None
        auto_evolved = is_autonomous_evolve(obs.get("proposal_id"))
        record = _event("promote", sha=current, lkg=current, proposal_id=obs["proposal_id"],
                        modules=obs["modules"], commit=commit, deploy_epoch=obs["deploy_epoch"],
                        reviewed_engines=meta.get("reviewed_engines", []), tested_on=meta.get("tested_on", ""),
                        auto_evolved=auto_evolved)
        if auto_evolved:
            alert_title = "【小r自主迭代】新版本已自动晋升"
            alert_body = (
                f"由小r自主迭代完成并自动晋升：{current}（提案 {obs['proposal_id']}，"
                f"模块：{', '.join(obs.get('modules') or [])}）"
            )
        else:
            alert_title = "Release promoted"
            alert_body = current
        _transaction(home, links={"lkg": current}, git_update=git_update, observe=dict(obs, active=False),
                     releases=[record],
                     alerts=[_alert("info", "evolve_done", alert_title, alert_body)])
        if auto_evolved:
            record["report_name"] = _write_auto_evolve_artifacts(home, current, obs, meta, commit)
    if auto_evolved:
        _trigger_github_sync_async(home)
    return record


def _cli():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    subs = parser.add_subparsers(dest="command", required=True)
    actions = {}
    for name in ("init", "deploy", "rollback", "promote", "freeze", "unfreeze", "blind",
                 "unblind", "status", "alerts", "alert-add", "alert-ack", "observe-status", "observe-update"):
        actions[name] = subs.add_parser(name, parents=[common])
    for name in ("init", "deploy"):
        actions[name].add_argument("--source-dir", "--source", required=name == "deploy")
        actions[name].add_argument("--sha", required=name == "deploy")
    actions["init"].add_argument("--backup-suffix", default=".bak-20261211-evolve")
    actions["deploy"].add_argument("--proposal-id", default="")
    actions["deploy"].add_argument("--review-decision", dest="review_decision_path")
    actions["deploy"].add_argument("--allow-unreviewed", action="store_true")
    actions["deploy"].add_argument("--observe-minutes", type=float)
    actions["deploy"].add_argument("--allow-outside-window", action="store_true")
    actions["deploy"].add_argument("--bypass-freeze", action="store_true")
    for name in ("deploy", "rollback"):
        actions[name].add_argument("--modules", "--module", nargs="+", action="extend")
    for name in ("freeze", "unfreeze", "blind", "unblind", "rollback"):
        actions[name].add_argument("--reason", default="")
    for name in ("promote", "rollback", "observe-update"):
        actions[name].add_argument("--expected-sha")
        actions[name].add_argument("--expected-started-at", type=float)
    actions["rollback"].add_argument("--force", action="store_true")
    actions["rollback"].add_argument("--expected-epoch", type=int)
    actions["promote"].add_argument("--review-meta", type=json.loads)
    actions["alerts"].add_argument("--unread-only", "--unread", action="store_true")
    actions["alerts"].add_argument("--limit", type=int, default=50)
    for name in ("level", "kind", "title", "body"):
        actions["alert-add"].add_argument("--" + name, required=True)
    selection = actions["alert-ack"].add_mutually_exclusive_group(required=True)
    selection.add_argument("--id", "--alert-id", dest="alert_id")
    selection.add_argument("--all", dest="ack_all", action="store_true")
    actions["observe-update"].add_argument("--set", dest="sets", action="append", required=True,
                                          metavar="FIELD=JSON")
    args = vars(parser.parse_args())
    cmd = args.pop("command")
    pretty = not args.pop("json", False)
    home = args.pop("home", None)
    handlers = {"init": init_layout, "deploy": deploy, "rollback": rollback, "promote": promote,
                "status": get_status, "alerts": list_alerts, "alert-add": append_alert, "alert-ack": ack_alert,
                "observe-status": get_observe, "observe-update": update_observe}
    try:
        if args.get("modules"):
            args["modules"] = [mod for item in args["modules"] for mod in item.split(",")]
        if "sets" in args:
            args["updates"] = {}
            for item in args.pop("sets"):
                key, value = item.split("=", 1)
                args["updates"][key] = json.loads(value)
        if cmd in {"freeze", "unfreeze", "blind", "unblind"}:
            result = set_flag(home, "blind" if "blind" in cmd else "frozen",
                              not cmd.startswith("un"), **args)
        else:
            result = handlers[cmd](home, **args)
        print(json.dumps(result, ensure_ascii=False, indent=2 if pretty else None))
        return 0
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(json.dumps({"error": str(detail).strip()}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(_cli())
