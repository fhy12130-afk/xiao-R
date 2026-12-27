"""Offline, isolated contract tests for both control-plane tunables files."""

import errno
import fcntl
import hashlib
import json
import os
import runpy
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Event

import pytest

PLANE = Path(__file__).resolve().parents[1] / "xiaor-cluster/control-plane"
TOOL = PLANE / "xiaor-tunectl"
C, A = "codex-task", "agy-task"


def load_script(name):
    loader = SourceFileLoader("isolated_test_module", str(PLANE / name))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


t = load_script("xiaor_tunables.py")


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("AGY_", "CODEX_TASK_")) or key in ("XIAOR_HOME", "AGENTS"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path / "site"))
    monkeypatch.setenv("AGY_TASK_STATE", str(tmp_path / ".local/state/agy-task"))
    monkeypatch.setenv("CODEX_TASK_STATE", str(tmp_path / ".local/state/codex-task"))


def cli(*args, success=True):
    result = subprocess.run(
        [sys.executable, TOOL, *args], text=True, capture_output=True, timeout=8, check=False
    )
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr
    return result


def put(target, **fields):
    path = t.config_path(target)
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    path.write_text(json.dumps({"version": 1, target.replace("-", "_"): fields}))
    path.chmod(0o600)
    return path


def snapshot_payload(path):
    return json.loads(path.read_bytes())["document"].encode("utf-8")


def test_root_resolution_and_state_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS", "~/alternate")
    assert t.resolve_xiaor_home() == tmp_path / "site"
    monkeypatch.delenv("XIAOR_HOME")
    assert t.resolve_xiaor_home() == tmp_path / "alternate"
    monkeypatch.delenv("AGENTS")
    for exists in (False, True):
        with monkeypatch.context() as m:
            m.setattr(Path, "is_dir", lambda p, exists=exists: exists and p == Path("/data/agents"))
            assert t.resolve_xiaor_home() == (Path("/data/agents") if exists else tmp_path / ".xiaor")
    for target in (C, A):
        base = target.upper().replace("-", "_")
        monkeypatch.setenv(base + "_TUNABLES_FILE", "~/custom/" + target)
        monkeypatch.setenv(base + "_STATE", "~/state/" + target)
        path = put(target, max_5h=7)
        assert path == tmp_path / "custom" / target
        assert t.load_config(target)["max_5h"] == 7
        assert snapshot_payload(tmp_path / "state" / target / t.SNAPSHOT) == path.read_bytes()


@pytest.mark.parametrize("target", [C, A])
def test_defaults_templates_partial_overrides_and_snapshots(target, tmp_path, monkeypatch):
    cfg = t.load_config(target)
    meta = cfg.pop("tunables")
    assert meta == {
        "version": 1,
        "state": "default",
        "revision": None,
        "warnings": [],
        "path": str(tmp_path / "site/router/tunables" / (target + ".json")),
        "sources": dict.fromkeys(cfg, "default"),
    }
    example = PLANE.parent / "config-templates/tunables" / (target + ".example.json")
    assert t._parse(target, example.read_bytes()) == cfg == t.DEFAULTS[target]
    assert (cfg["max_5h"], cfg["max_day"]) == ((0, 120) if target == A else (40, 80))
    path = put(target, max_5h=7, max_day=10)
    raw = path.read_bytes()
    env = t.ENV_NAMES[target]
    monkeypatch.setenv(env["max_day"], "9")
    cfg = t.load_config(target)
    meta = cfg["tunables"]
    assert (cfg["max_5h"], cfg["max_day"], meta["state"]) == (7, 9, "loaded")
    assert meta["sources"] == {
        **dict.fromkeys(t.DEFAULTS[target], "default"),
        "max_5h": "json",
        "max_day": "env",
    }
    snap = t.state_dir(target) / t.SNAPSHOT
    assert stat.S_IMODE(snap.stat().st_mode) == 0o600
    assert snapshot_payload(snap) == raw
    assert meta["revision"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    monkeypatch.delenv(env["max_day"])
    path.write_text('{"version":1,"password":"sensitive"}')
    for damage in ("bad json", "missing", "symlink"):
        if damage == "missing":
            path.unlink()
        elif damage == "symlink":
            path.symlink_to(snap)
        cfg = t.load_config(target)
        assert (cfg["max_5h"], cfg["max_day"]) == (7, 10)
        assert cfg["tunables"]["state"] == "degraded"
        assert cfg["tunables"]["revision"] == meta["revision"]
        assert cfg["tunables"]["sources"]["max_day"] == "snapshot"
        assert cfg["tunables"]["warnings"] and "sensitive" not in str(cfg)
        assert snapshot_payload(snap) == raw
    path.unlink()
    put(target, max_5h=3)
    recovered = t.load_config(target)
    assert recovered["tunables"]["state"] == "loaded" and not recovered["tunables"]["warnings"]
    assert snapshot_payload(snap) == path.read_bytes() != raw


@pytest.mark.parametrize("target", [C, A])
def test_env_names_and_joint_overrides(target, monkeypatch):
    updates = {
        C: {
            "max_5h": 101,
            "max_day": 110,
            "max_concurrency": 3,
            "pacing_sec": 20.5,
            "default_model": "gpt-6.2-sol",
            "default_effort": "ultra",
        },
        A: {
            "max_5h": 16,
            "max_day": 17,
            "interactive_max_5h": 101,
            "interactive_max_day": 135,
            "selftask_max_5h": 11,
            "selftask_max_day": 12,
            "xiaor_bg_max_5h": 51,
            "xiaor_bg_max_day": 52,
            "batch_pacing_sec": 2.25,
        },
    }[target]
    variables = {
        C: (
            "CODEX_TASK_MAX_5H",
            "CODEX_TASK_MAX_DAY",
            "CODEX_TASK_MAX_CONCURRENCY",
            "CODEX_TASK_PACING_SEC",
            "CODEX_TASK_MODEL",
            "CODEX_TASK_EFFORT",
        ),
        A: (
            "AGY_TASK_MAX_5H",
            "AGY_TASK_MAX_DAY",
            "AGY_TASK_MAX_5H_INTERACTIVE",
            "AGY_TASK_MAX_DAY_INTERACTIVE",
            "AGY_TASK_MAX_5H_SELFTASK",
            "AGY_TASK_MAX_DAY_SELFTASK",
            "AGY_TASK_MAX_5H_XIAOR_BG",
            "AGY_TASK_MAX_DAY_XIAOR_BG",
            "AGY_BATCH_PACING_SEC",
        ),
    }[target]
    for name, value in zip(variables, updates.values()):
        monkeypatch.setenv(name, str(value))
    cfg = t.load_config(target)
    assert cfg.pop("tunables")["sources"] == dict.fromkeys(updates, "env")
    assert cfg == updates
    put(target, max_day=65, max_5h=7)
    monkeypatch.setenv(variables[1], "private-env-value")
    cfg = t.load_config(target)
    assert cfg["max_day"] == 65 and "private-env-value" not in str(cfg)
    if target == C:
        assert cfg["max_5h"] == 7 and cfg["max_concurrency"] == 3
        assert len(cfg["tunables"]["warnings"]) == 2
    else:
        monkeypatch.setenv("AGY_TASK_MAX_5H_INTERACTIVE", "200")
        monkeypatch.setenv("AGY_TASK_MAX_DAY_INTERACTIVE", "500")
        monkeypatch.setenv("AGY_TASK_MAX_5H_SELFTASK", "170")
        monkeypatch.setenv("AGY_TASK_MAX_DAY_SELFTASK", "300")
        cfg = t.load_config(target)
        assert cfg["interactive_max_5h"] == 60 and cfg["selftask_max_5h"] == 25
        assert cfg["tunables"]["sources"]["batch_pacing_sec"] == "env"


@pytest.mark.parametrize(
    "target,flag",
    [(C, "CODEX_TASK_SKIP_AUTH_CHECK"), (C, "CODEX_TASK_ALLOW_TEST_PACING"), (A, "AGY_ALLOW_TEST_PACING")],
)
def test_pacing_exception_is_env_only(target, flag, monkeypatch):
    key = "pacing_sec" if target == C else "batch_pacing_sec"
    env = t.ENV_NAMES[target][key]
    put(target, **{key: 23.5})
    for value in ("0", "-1", "nan", "Inf", "1e300", "sensitive"):
        monkeypatch.setenv(env, value)
        cfg = t.load_config(target)
        assert cfg[key] == 23.5 and cfg["tunables"]["warnings"]
        assert "sensitive" not in str(cfg)
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv(env, "0")
    assert t.load_config(target)[key] == 0.0
    monkeypatch.delenv(env)
    put(target, **{key: 0})
    assert t.load_config(target)["tunables"]["state"] == "degraded"
    with pytest.raises(t.ConfigError):
        t.validate_fields(target, {key: 0})


@pytest.mark.parametrize(
    "target,key,lo,hi",
    [
        (C, "max_5h", 1, 200),
        (C, "max_day", 1, 500),
        (C, "max_concurrency", 1, 4),
        (C, "pacing_sec", 15.0, 3600.0),
        (A, "batch_pacing_sec", 1.0, 600.0),
        *(
            (A, prefix + key, minimum, limit)
            for prefix in ("", "interactive_", "selftask_", "xiaor_bg_")
            for key, minimum, limit in (("max_5h", 0, 200), ("max_day", 1, 600))
        ),
    ],
)
def test_inclusive_bounds_and_strict_types(target, key, lo, hi):
    base = {k: 1 for k in t.DEFAULTS[target] if "max_" in k and k != "max_concurrency"}
    if key.endswith("_5h"):
        base[key.removesuffix("5h") + "day"] = 200
    for value in (lo, hi):
        t.validate_fields(target, {**base, key: value})
    invalid = [lo - 1, hi + 1, None, True, False, str(lo), [], {}, float("nan"), float("inf")]
    if type(lo) is int:
        invalid.append(1.0)
    for value in invalid:
        with pytest.raises(t.ConfigError, match=key):
            t.validate_fields(target, {**base, key: value})


def test_combinations_limits_and_whitelists():
    for p in ("", "interactive_", "selftask_", "xiaor_bg_"):
        with pytest.raises(t.ConfigError, match="max_day"):
            t.validate_fields(A, {p + "max_5h": 99, p + "max_day": 98})
    with pytest.raises(t.ConfigError, match="max_day"):
        t.validate_fields(C, {"max_5h": 81})
    limits = {key: (85 if key.endswith("5h") else 325) for key in t.DEFAULTS[A] if "max_" in key}
    t.validate_fields(A, limits)
    for key, maximum in (("max_5h", 340), ("max_day", 1300)):
        with pytest.raises(t.ConfigError, match=str(maximum)):
            t.validate_fields(A, {**limits, key: limits[key] + 1})
    for model in ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"):
        for effort in ("low", "medium", "high", "xhigh", "ultra"):
            t.validate_fields(C, {"default_model": model, "default_effort": effort})
    for field in ("default_effort", "default_model"):
        for value in ("invalid", "HIGH", "gpt-6.3-astra\n", "-flag", "", None, 0, [], True):
            with pytest.raises(t.ConfigError):
                t.validate_fields(C, {field: value})
    for key in (
        "proxy",
        "no_proxy",
        "disable_proxy",
        "disable_sg",
        "skip_auth_check",
        "allow_api_provider",
        "provider_override",
        "codex_bin",
        "consec_fail_limit",
        "rate_cooldown_sec",
        "auth_cooldown_sec",
        "consec_cooldown_sec",
        "unknown",
    ):
        put(C, max_5h=1, **{key: "sensitive"})
        cfg = t.load_config(C)
        assert cfg["tunables"]["state"] == "rejected" and cfg["max_5h"] == 40
        assert cfg["tunables"]["warnings"] and "sensitive" not in str(cfg)


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b"null",
        b"{}",
        b'{"version":1}',
        b'{"codex_task":{}}',
        b'{"version":1,"agy_task":{}}',
        b'{"version":1,"codex_task":[]}',
        b'{"version":1,"codex_task":null}',
        b'{"version":1,"codex_task":{},"extra":1}',
        b'{"version":1,"version":1,"codex_task":{}}',
        b'{"version":1,"codex_task":{"max_5h":1,"max_5h":2}}',
        b'{"version":1,"codex_task":{"max_5h":5,"max_day":4}}',
        b'{"version":1,"codex_task":{"unknown":"secret-value"}}',
        b"\xff",
        b"[" * 5000,
        *(b'{"version":' + v + b',"codex_task":{}}' for v in (b"1.0", b"true", b"null", b'"1"', b"2")),
        *(
            b'{"version":1,"codex_task":{"pacing_sec":' + v + b"}}"
            for v in (b"null", b"true", b'"25"', b"NaN", b"Infinity", b"-Infinity", b"1e9999")
        ),
    ],
)
def test_reject_entire_invalid_document(raw):
    path = put(C)
    path.write_bytes(raw)
    cfg = t.load_config(C)
    assert cfg["max_5h"] == 40 and cfg["tunables"]["state"] == "rejected"
    assert cfg["tunables"]["warnings"] and "secret-value" not in str(cfg)
    assert not (t.state_dir(C) / t.SNAPSHOT).exists()


@pytest.mark.parametrize(
    "damage",
    [
        "symlink",
        "hardlink",
        "dangling",
        "symlink_parent",
        "symlink_ancestor",
        "world_writable",
        "group_writable",
        "unsafe_parent",
        "directory",
        "fifo",
        "oversize",
        "owner",
    ],
)
def test_unsafe_files_never_read_or_block(damage, tmp_path, monkeypatch):
    path = put(A, max_day=500)
    if damage in ("symlink", "hardlink", "dangling"):
        peer = path.rename(tmp_path / "alternate")
        if damage == "hardlink":
            os.link(peer, path)
        else:
            path.symlink_to(peer if damage == "symlink" else tmp_path / "missing")
    elif damage.startswith("symlink_"):
        directory = path.parent if damage == "symlink_parent" else tmp_path / "site"
        directory.symlink_to(directory.rename(tmp_path / "alternate"), target_is_directory=True)
    elif damage in ("world_writable", "group_writable"):
        path.chmod(0o602 if damage == "world_writable" else 0o620)
    elif damage == "unsafe_parent":
        path.parent.chmod(0o770)
    elif damage == "directory":
        path.unlink()
        path.mkdir()
    elif damage == "fifo":
        path.unlink()
        os.mkfifo(path)
        meta = json.loads(cli("validate", A, success=False).stdout)[A]
        assert meta["state"] == "rejected" and meta["warnings"]
        return
    elif damage == "oversize":
        path.write_bytes(path.read_bytes().ljust(65537))
    else:
        real_fstat, inode = os.fstat, path.stat().st_ino

        def wrong_uid(fd):
            st = real_fstat(fd)
            if st.st_ino == inode:
                parts = list(st)
                parts[stat.ST_UID] = os.geteuid() + 1
                return os.stat_result(parts)
            return st

        monkeypatch.setattr(os, "fstat", wrong_uid)
    cfg = t.load_config(A)
    assert cfg["max_day"] == 120
    assert cfg["tunables"]["state"] == "rejected" and cfg["tunables"]["warnings"]


def test_exact_size_sticky_ancestor_and_untrusted_snapshot(tmp_path):
    path = put(A, max_5h=6)
    path.parent.parent.chmod(0o1777)
    path.write_bytes(path.read_bytes().ljust(65536))
    assert t.load_config(A)["max_5h"] == 6
    snap = t.state_dir(A) / t.SNAPSHOT
    path.unlink()
    snap.chmod(0o644)
    assert t.load_config(A)["tunables"]["state"] == "rejected"
    original = snap.rename(tmp_path / "external")
    original.chmod(0o600)
    snap.symlink_to(original)
    assert t.load_config(A)["tunables"]["state"] == "rejected"
    put(A, max_5h=8)
    cfg = t.load_config(A)
    assert cfg["max_5h"] == 8 and cfg["tunables"]["warnings"]
    assert snap.is_symlink() and json.loads(snapshot_payload(original))["agy_task"]["max_5h"] == 6


def test_cli_concurrent_merges_and_audit(monkeypatch):
    monkeypatch.setenv("CODEX_TASK_MAX_DAY", "200")
    changes = [
        ("--max-5h", "20"),
        ("--max-day", "100"),
        ("--max-concurrency", "3"),
        ("--pacing-sec", "19.5"),
        ("--default-model", "gpt-6.1-sol"),
        ("--default-effort", "ultra"),
    ]

    def update(pair):
        cli("set", C, *pair, "--reason", "正常调整" if pair == changes[0] else "password=sensitive-value")

    with ThreadPoolExecutor(max_workers=len(changes)) as pool:
        list(pool.map(update, changes))
    path = t.config_path(C)
    snap = t.state_dir(C) / t.SNAPSHOT
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert snapshot_payload(snap) == path.read_bytes()
    assert json.loads(path.read_bytes()) == {
        "version": 1,
        "codex_task": {
            "max_5h": 20,
            "max_day": 100,
            "max_concurrency": 3,
            "pacing_sec": 19.5,
            "default_model": "gpt-6.1-sol",
            "default_effort": "ultra",
        },
    }
    shown = json.loads(cli("show").stdout)
    assert shown[A]["state"] == "default" and shown[C]["state"] == "loaded"
    assert shown[C]["effective"]["max_day"] == 200 and shown[C]["sources"]["max_day"] == "env"
    log = t.state_dir(C) / "tunables-audit.jsonl"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert "sensitive-value" not in log.read_text()
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(records) == len(changes) and all(
        len(r["diff"]) == 1 and r["ts"] > 0 and r["target"] == C for r in records
    )
    assert {r["reason"] for r in records} == {"正常调整", "[REDACTED]"}
    assert {"max_day": {"before": None, "after": 100}} in [r["diff"] for r in records]
    assert not list(path.parent.glob(".tmp-*"))
    cli("validate", "all")
    monkeypatch.delenv("CODEX_TASK_MAX_DAY")
    path.unlink()
    assert json.loads(cli("validate", C, success=False).stdout)[C]["state"] == "degraded"
    cli("set", C, "--max-day", "99")
    assert json.loads(path.read_bytes())["codex_task"]["max_5h"] == 20
    path.write_text("sensitive-value")
    result = cli("validate", success=False)
    assert "sensitive-value" not in result.stdout + result.stderr
    cli("set", C, "--max-day", "90", success=False)
    assert path.read_text() == "sensitive-value"
    cli("reset", C, success=False)
    assert path.read_text() == "sensitive-value"
    path.unlink()  # The invalid file was removed by its owner, leaving our bound snapshot.
    cfg = json.loads(cli("reset", C, "--reason", "恢复默认").stdout)[C]
    assert cfg["state"] == "default" and cfg["effective"] == t.DEFAULTS[C]
    assert not path.exists() and not snap.exists()
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["action"] == "reset" and last["diff"]["max_day"] == {"before": 99, "after": None}


def test_cli_rejected_edits_and_no_secret_echo(monkeypatch):
    monkeypatch.setenv("AGY_ALLOW_TEST_PACING", "1")
    cli(
        "set",
        A,
        "--max-5h",
        "11",
        "--max-day",
        "12",
        "--interactive-max-5h",
        "100",
        "--interactive-max-day",
        "140",
        "--selftask-max-5h",
        "50",
        "--selftask-max-day",
        "60",
        "--xiaor-bg-max-5h",
        "30",
        "--xiaor-bg-max-day",
        "70",
        "--batch-pacing-sec",
        "2.25",
    )
    path = t.config_path(A)
    raw = path.read_bytes()
    log = t.state_dir(A) / "tunables-audit.jsonl"
    audit = log.read_bytes()
    for flag, value, field in (
        ("--max-5h", "13", "max_5h"),
        ("--max-5h", "sensitive-value", "max_5h"),
        ("--batch-pacing-sec", "0", "batch_pacing_sec"),
        ("--max-day", "601", "max_day"),
        ("--batch-pacing-sec", "NaN", "batch_pacing_sec"),
    ):
        proc = cli("set", A, flag, value, success=False)
        assert field in proc.stderr and "sensitive-value" not in proc.stderr + proc.stdout
    cli("set", A, "--max-5h", "180", "--max-day", "220", success=False)
    cli("set", A, "--max-day", "600", "--interactive-max-day", "600", success=False)
    assert path.read_bytes() == raw and log.read_bytes() == audit
    for flag in ("--default-model", "--default-effort", "--proxy", "--max-con"):
        proc = cli("set", C, flag, "sensitive-value", success=False)
        assert "sensitive-value" not in proc.stdout + proc.stderr
    assert not t.config_path(C).exists()


@pytest.mark.parametrize("bad_file", ["config", "snapshot", "lock", "state_lock", "audit"])
def test_editor_rejects_links_before_mutation(tmp_path, bad_file):
    path = put(C, max_5h=5)
    state = t.state_dir(C)
    state.mkdir(parents=True, mode=0o700)
    target = {
        "config": path,
        "snapshot": state / t.SNAPSHOT,
        "lock": path.parent / ".tunables.lock",
        "state_lock": state / ".tunables.lock",
        "audit": state / "tunables-audit.jsonl",
    }[bad_file]
    victim = tmp_path / "victim"
    initial = path.read_bytes()
    victim.write_bytes(initial)
    target.unlink(missing_ok=True)
    target.symlink_to(victim)
    cli("set", C, "--max-5h", "10", success=False)
    cli("reset", C, success=False)
    assert target.is_symlink() and victim.read_bytes() == path.read_bytes() == initial


@pytest.mark.parametrize(
    "script", ["codex-task", "agy-task", "agentctl", "xiaor-tunectl", "xiaor_agy_guard.py"]
)
def test_no_workspace_module_shadowing(script, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("xiaor_tunables", "xiaor_agy_guard"):
        (tmp_path / (name + ".py")).write_text("raise RuntimeError('untrusted import')")
        monkeypatch.delitem(sys.modules, name, raising=False)
    assert load_script(script)
    assert runpy.run_path(str(PLANE / script))["__file__"] == str(PLANE / script)


@pytest.mark.parametrize("engine", ["codex", "gemini"])
def test_audit_outputs_reject_sensitive_and_linked_paths(tmp_path, monkeypatch, engine):
    audit = load_script("audit-" + engine)

    def forbidden(*args, **kwargs):
        pytest.fail("must reject before starting audit")

    monkeypatch.setattr(audit.subprocess, "run", forbidden)
    site = t.resolve_xiaor_home()
    review = tmp_path / "ordinary"
    review.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(review, target_is_directory=True)
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    for dest in (
        tmp_path / "opt/bin",
        site / "router/tunables",
        site / "router/agy-router-settings.json",
        t.state_dir(C),
        t.state_dir(A),
        alias / "nested",
    ):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "gemini_task.md").write_text("question")
        monkeypatch.setattr(sys, "argv", ["audit-" + engine, str(dest)])
        assert audit.main() != 0
        assert not (dest / (engine + ".json")).exists()
    (review / "gemini_task.md").write_text("question")
    monkeypatch.setattr(sys, "argv", ["audit-" + engine, str(review)])
    for name in (engine + "_raw.log", engine + ".json"):
        output = review / name
        output.symlink_to(victim)
        assert audit.main() != 0
        output.unlink()
    assert victim.read_text() == "untouched"


def test_lock_creation_race_reopens_existing_winner(tmp_path, monkeypatch):
    real_open = os.open
    seen = []

    def race(path, flags, mode=0o777, *, dir_fd=None):
        if path == ".tunables.lock" and flags & os.O_CREAT and not seen:
            # Another process created the file but our O_CREAT sees ENOENT.
            winner = real_open(path, flags, mode, dir_fd=dir_fd)
            seen.append(os.fstat(winner).st_ino)
            os.close(winner)
            raise FileNotFoundError
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", race)
    lock = tmp_path / ".tunables.lock"
    with t.file_lock(lock):
        assert seen == [lock.stat().st_ino]


def test_malformed_path_env_falls_back_for_readers_but_cannot_redirect_edits(monkeypatch):
    path = put(C, max_5h=7)
    monkeypatch.setenv("CODEX_TASK_TUNABLES_FILE", "~unknown_private_user_18503/config")
    result = cli("show", C)
    current = json.loads(result.stdout)[C]
    assert current["effective"]["max_5h"] == 7
    assert current["warnings"] and "unknown_private_user" not in result.stdout + result.stderr
    before = path.read_bytes()
    for args in (("set", C, "--max-5h", "8"), ("reset", C)):
        bad = cli(*args, success=False)
        assert "unknown_private_user" not in bad.stderr + bad.stdout
        assert path.read_bytes() == before


def test_codex_legacy_daily_env_alone_clamps_default_5h(monkeypatch):
    monkeypatch.setenv("CODEX_TASK_MAX_DAY", "30")
    cfg = t.load_config(C)
    assert (cfg["max_5h"], cfg["max_day"]) == (30, 30)
    meta = cfg["tunables"]
    assert meta["sources"]["max_5h"] == meta["sources"]["max_day"] == "env"
    warning, = meta["warnings"]
    assert "max_5h" in warning and "CODEX_TASK_MAX_DAY" in warning
    monkeypatch.delenv("CODEX_TASK_MAX_DAY")
    restored = t.load_config(C)
    assert (restored["max_5h"], restored["max_day"]) == (40, 80)


@pytest.mark.parametrize("target,prefix", [(C, ""), *((A, p) for p in t.PREFIXES)])
def test_daily_env_clamps_inherited_json_limits_only_at_runtime(target, prefix, monkeypatch):
    short, daily = prefix + "max_5h", prefix + "max_day"
    path = put(target, **{short: 7, daily: 65})
    raw = path.read_bytes()
    monkeypatch.setenv(t.ENV_NAMES[target][daily], "5")
    cfg = t.load_config(target)
    assert (cfg[short], cfg[daily]) == (5, 5)
    assert t.ENV_NAMES[target][daily] in str(cfg["tunables"]["warnings"])
    assert path.read_bytes() == snapshot_payload(t.state_dir(target) / t.SNAPSHOT) == raw
    monkeypatch.setenv(t.ENV_NAMES[target][daily], "8")
    cfg = t.load_config(target)
    assert (cfg[short], cfg[daily]) == (7, 8)
    assert cfg["tunables"]["sources"][short] == "json" and not cfg["tunables"]["warnings"]


def test_daily_env_keeps_unlimited_5h(monkeypatch):
    monkeypatch.setenv("AGY_TASK_MAX_DAY", "1")
    cfg = t.load_config(A)
    assert (cfg["max_5h"], cfg["max_day"]) == (0, 1)
    assert cfg["tunables"]["sources"]["max_5h"] == "default" and not cfg["tunables"]["warnings"]


def test_conflicting_env_keeps_compatible_reduction(monkeypatch):
    put(C, max_5h=7, max_day=65)
    monkeypatch.setenv("CODEX_TASK_MAX_5H", "6")
    monkeypatch.setenv("CODEX_TASK_MAX_DAY", "5")
    cfg = t.load_config(C)
    assert (cfg["max_5h"], cfg["max_day"]) == (6, 65)
    assert cfg["tunables"]["sources"]["max_5h"] == "env"
    assert len(cfg["tunables"]["warnings"]) == 1


def test_duplicate_cli_options_and_audit_credential_aliases():
    cli("set", C, "--max-5h", "9", "--reason", "pwd=private-value")
    log = t.state_dir(C) / "tunables-audit.jsonl"
    assert "private-value" not in log.read_text()
    for name in ("access-key", "passphrase", "ACCESS_KEY", "Bearer", "token", "密码"):
        assert "private-value" not in t._safe_reason(f"{name}=private-value")
    before = log.read_bytes()
    bad = cli("set", C, "--max-5h", "999", "--max-5h", "2", success=False)
    assert "max_5h" in bad.stderr and "999" not in bad.stderr
    assert t.load_config(C)["max_5h"] == 9 and log.read_bytes() == before


def test_mac_output_case_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    home = t._absolute(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XIAOR_HOME", str(home / "site"))
    for path in (home / "OPT/BIN/cli", home / "site/Router/Tunables/config"):
        with pytest.raises(ValueError):
            t.validate_output_path(path)


@pytest.mark.parametrize(("target", "other"), [(C, A), (A, C)])
def test_reset_refuses_foreign_or_unrecognized_configuration(target, other, monkeypatch, tmp_path):
    cli("set", target, "--max-5h", "5")
    protected = [t.config_path(target), t.state_dir(target) / t.SNAPSHOT,
                 t.state_dir(target) / "tunables-audit.jsonl"]
    original = [p.read_bytes() for p in protected]
    custom = tmp_path / "custom.json"
    var = target.replace("-", "_").upper() + "_TUNABLES_FILE"
    for victim in (put(other, max_day=55, max_5h=9), custom):
        if victim == custom:
            victim.write_text("do not remove: private-value")
            victim.chmod(0o600)
        before = victim.read_bytes()
        monkeypatch.setenv(var, str(victim))
        error = cli("reset", target, success=False).stderr
        assert json.loads(error)["transaction"] == "not_committed"
        assert target.replace("-", "_") in error and "private-value" not in error
        assert victim.read_bytes() == before
        assert [p.read_bytes() for p in protected] == original
    # An unrelated snapshot must survive even a valid reset of a different path.
    put(target, max_5h=6)
    cli("reset", target)
    assert not custom.exists() and protected[1].read_bytes() == original[1]


@pytest.mark.parametrize("target", [A, C])
@pytest.mark.parametrize("variable", ["root", "file"])
def test_snapshot_source_change_cannot_restore_or_merge(target, variable, tmp_path, monkeypatch):
    first = put(target, max_5h=3, max_day=75)
    original = t.load_config(target)
    saved = t.state_dir(target) / t.SNAPSHOT
    envelope = json.loads(saved.read_bytes())
    assert envelope["target"] == target and envelope["path"] == str(first.resolve())
    if variable == "root":
        monkeypatch.setenv("XIAOR_HOME", str(tmp_path / "second"))
    else:
        name = target.upper().replace("-", "_") + "_TUNABLES_FILE"
        monkeypatch.setenv(name, str(tmp_path / "second/other.json"))
    second = t.config_path(target)
    missing = t.load_config(target)
    assert missing["max_5h"] == t.DEFAULTS[target]["max_5h"]
    assert missing["tunables"]["revision"] is None and missing["tunables"]["warnings"]
    put(target, max_5h=-1)
    bad = t.load_config(target)
    assert bad["tunables"]["state"] == "rejected"
    assert bad["tunables"]["revision"] != original["tunables"]["revision"]
    second.unlink()
    cli("set", target, "--max-day", "90")
    assert json.loads(second.read_bytes())[target.replace("-", "_")] == {"max_day": 90}
    assert first.exists()
    second.unlink()
    fallback = t.load_config(target)
    assert fallback["tunables"]["state"] == "degraded" and fallback["max_day"] == 90
    assert fallback["max_5h"] == t.DEFAULTS[target]["max_5h"]


def test_snapshot_target_must_match_even_with_same_path():
    path = put(A, max_5h=2)
    t.load_config(A)
    snap = t.state_dir(A) / t.SNAPSHOT
    content = json.loads(snap.read_bytes())
    content["target"] = C
    snap.write_text(json.dumps(content))
    path.unlink()
    cfg = t.load_config(A)
    assert cfg["max_5h"] == 0 and cfg["tunables"]["revision"] is None
    cli("set", A, "--max-day", "95")
    assert json.loads(path.read_bytes())["agy_task"] == {"max_day": 95}


def test_legacy_snapshot_validated_and_migrated_only_at_installation_default(monkeypatch):
    monkeypatch.delenv("XIAOR_HOME")
    is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda p: False if p == Path("/data/agents") else is_dir(p))
    raw = b'{"version":1,"codex_task":{"max_5h":12}}'
    saved = t.state_dir(C) / t.SNAPSHOT
    t.ensure_directory(saved.parent)
    saved.write_bytes(raw)
    saved.chmod(0o600)
    monkeypatch.setenv("CODEX_TASK_TUNABLES_FILE", "~/elsewhere/config.json")
    assert t.load_config(C)["max_5h"] == 40
    monkeypatch.delenv("CODEX_TASK_TUNABLES_FILE")
    cfg = t.load_config(C)
    assert cfg["max_5h"] == 12 and cfg["tunables"]["state"] == "degraded"
    assert snapshot_payload(saved) == raw
    assert json.loads(saved.read_bytes())["path"] == str(t.config_path(C).resolve())
    saved.write_bytes(b'{"version":1,"codex_task":{"max_5h":0}}')
    assert t.load_config(C)["tunables"]["state"] == "rejected"


@pytest.mark.parametrize("target", [C, A])
def test_new_state_is_private_under_shared_umask(target):
    proc = subprocess.run([sys.executable, TOOL, "set", target, "--max-5h", "7"], umask=0o002,
                          check=False, capture_output=True, text=True, timeout=5)
    assert proc.returncode == 0, proc.stderr
    path, state = t.config_path(target), t.state_dir(target)
    for root in (path.parent, state):
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for entry in (path, path.parent / ".tunables.lock", state / ".tunables.lock", state / t.SNAPSHOT,
                  state / "tunables-audit.jsonl"):
        assert stat.S_IMODE(entry.stat().st_mode) == 0o600


@pytest.mark.parametrize("which", ["directory", "configuration", "lock", "state", "audit"])
def test_editor_rejects_existing_group_write_instead_of_fixing_it(which):
    cli("set", C, "--max-5h", "5")
    config, state = t.config_path(C), t.state_dir(C)
    obj = {"directory": config.parent, "configuration": config, "state": state,
           "lock": state / ".tunables.lock", "audit": state / "tunables-audit.jsonl"}[which]
    mode = 0o775 if obj.is_dir() else 0o664
    obj.chmod(mode)
    before = config.read_bytes()
    rejected = cli("set", C, "--max-5h", "7", success=False)
    assert json.loads(rejected.stderr)["transaction"] == "not_committed"
    assert config.read_bytes() == before and stat.S_IMODE(obj.stat().st_mode) == mode


@pytest.mark.parametrize("op", ["set", "reset", "create", "unchanged"])
@pytest.mark.parametrize("fault", ["write", "short_write", "fsync"])
def test_audit_failure_rolls_back_every_file(op, fault, monkeypatch, capsys):
    tool = load_script("xiaor-tunectl")
    path, state = t.config_path(C), t.state_dir(C)
    if op != "create":
        cli("set", C, "--max-5h", "13")
        path.chmod(0o644)
    else:
        t.ensure_directory(state)
    snap = state / t.SNAPSHOT
    audit = state / "tunables-audit.jsonl"
    if not audit.exists():
        audit.touch(mode=0o600)
    files = (path, snap, audit)

    def files_before_after():
        return [(p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None for p in files]

    before = files_before_after()
    original_write, original_fsync = os.write, os.fsync
    attempts = []

    def fail_write(fd, data):
        if os.fstat(fd).st_ino == audit.stat().st_ino:
            attempts.append(True)
            if fault == "short_write":
                return original_write(fd, data[:4])
            if fault == "write":
                raise OSError("private-value")
        return original_write(fd, data)

    def fail_sync(fd):
        if fault == "fsync" and len(attempts) == 1 and os.fstat(fd).st_ino == audit.stat().st_ino:
            attempts.append(True)
            raise OSError("private-value")
        return original_fsync(fd)

    monkeypatch.setattr(os, "write", fail_write)
    monkeypatch.setattr(os, "fsync", fail_sync)
    argv = ["reset", C] if op == "reset" else ["set", C, "--max-5h", "13" if op == "unchanged" else "7"]
    assert tool.main(argv) != 0
    err = capsys.readouterr().err
    assert attempts and json.loads(err)["transaction"] == "rolled_back"
    assert "audit" in err and "private-value" not in err
    assert files_before_after() == before


def test_failed_rollback_has_explicit_partial_commit(monkeypatch, capsys):
    tool = load_script("xiaor-tunectl")
    cli("set", C, "--max-5h", "10")
    original_restore = tool.tunables._restore

    def fail_audit(*args):
        raise OSError("private-value")

    def fail_restore(path, *args, **kwargs):
        if path == t.config_path(C):
            raise OSError("private-value")
        original_restore(path, *args, **kwargs)

    monkeypatch.setattr(os, "write", fail_audit)
    monkeypatch.setattr(tool.tunables, "_restore", fail_restore)
    assert tool.main(["set", C, "--max-5h", "22"]) != 0
    error = capsys.readouterr().err
    assert "private-value" not in error and json.loads(error)["transaction"] == "partial_commit"
    assert json.loads(t.config_path(C).read_bytes())["codex_task"]["max_5h"] == 22
    assert json.loads(snapshot_payload(t.state_dir(C) / t.SNAPSHOT))["codex_task"]["max_5h"] == 10


@pytest.mark.parametrize("prefix", ["", "interactive_", "selftask_", "xiaor_bg_"])
def test_agy_zero_allowed_only_for_5h_across_cli_json_and_env(prefix, monkeypatch):
    short, daily = prefix + "max_5h", prefix + "max_day"
    cli("set", A, "--" + short.replace("_", "-"), "0", "--" + daily.replace("_", "-"), "1")
    assert json.loads(t.config_path(A).read_bytes())["agy_task"] == {short: 0, daily: 1}
    cfg = t.load_config(A)
    assert (cfg[short], cfg[daily], cfg["tunables"]["sources"][short]) == (0, 1, "json")
    cli("set", A, "--" + daily.replace("_", "-"), "0", success=False)

    put(A, **{short: 1, daily: 2})
    monkeypatch.setenv(t.ENV_NAMES[A][daily], "0")
    cfg = t.load_config(A)
    assert (cfg[short], cfg[daily]) == (1, 2)
    assert t.ENV_NAMES[A][daily] in str(cfg["tunables"]["warnings"])
    monkeypatch.setenv(t.ENV_NAMES[A][short], "0")
    monkeypatch.setenv(t.ENV_NAMES[A][daily], "1")
    cfg = t.load_config(A)
    assert (cfg[short], cfg[daily], cfg["tunables"]["sources"][short]) == (0, 1, "env")
    assert not cfg["tunables"]["warnings"]


def test_audit_reason_aliases_cover_short_secrets():
    for key in ("credential", "credentials", "session_id", "Session-Id", "private_key", "cookie", "AUTHORIZATION"):
        cli("set", C, "--max-5h", "10", "--reason", f"change {key}=aB9")
    lines = (t.state_dir(C) / "tunables-audit.jsonl").read_text().splitlines()
    assert len(lines) == 7
    assert all("aB9" not in line and json.loads(line)["reason"] == "[REDACTED]" for line in lines)


@pytest.mark.parametrize("target", [C, A])
@pytest.mark.parametrize("remove_source", [False, True])
def test_reset_invalidates_other_state_and_prevents_stale_merge(target, remove_source, tmp_path, monkeypatch):
    cli("set", target, "--max-5h", "7")
    path = t.config_path(target)
    marker = t._epoch_path(target, path)
    initial = marker.read_bytes()
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    other = tmp_path / "other"
    assert t.load_config(target, state_dir=other)["max_5h"] == 7
    assert json.loads((other / t.SNAPSHOT).read_bytes())["reset_epoch"] == json.loads(initial)
    if remove_source:
        path.unlink()
        assert t.load_config(target, state_dir=other)["tunables"]["state"] == "degraded"
    cli("reset", target)
    assert marker.read_bytes() != initial
    monkeypatch.setenv(target.upper().replace("-", "_") + "_STATE", str(other))
    reset = json.loads(cli("validate", target).stdout)[target]
    assert reset["state"] == "default" and reset["effective"] == t.DEFAULTS[target]
    assert reset["revision"] is None
    if remove_source:
        # Losing a protected generation marker must not revive a pre-reset snapshot either.
        marker.unlink()
        assert t.load_config(target)["tunables"]["state"] == "default"
    cli("set", target, "--max-day", "150")
    assert json.loads(path.read_bytes())[target.replace("-", "_")] == {"max_day": 150}
    path.unlink()
    current = t.load_config(target)
    assert current["max_day"] == 150 and current["tunables"]["state"] == "degraded"


def test_epoch_is_per_source_even_in_shared_directory(tmp_path, monkeypatch):
    paths = [tmp_path / "source" / f"{i}.json" for i in range(2)]
    for i, path in enumerate(paths):
        monkeypatch.setenv("AGY_TASK_TUNABLES_FILE", str(path))
        cli("set", A, "--max-5h", str(5 + i))
        assert t.load_config(A, state_dir=tmp_path / f"other{i}")["max_5h"] == 5 + i
    cli("reset", A)
    monkeypatch.setenv("AGY_TASK_TUNABLES_FILE", str(paths[0]))
    paths[0].unlink()
    cfg = t.load_config(A, state_dir=tmp_path / "other0")
    assert cfg["max_5h"] == 5 and cfg["tunables"]["state"] == "degraded"


@pytest.mark.parametrize("op", ["create", "set", "reset"])
def test_uncommitted_edits_never_visible_across_states(op, tmp_path, monkeypatch):
    path = t.config_path(C)
    other = tmp_path / "other"
    if op != "create":
        cli("set", C, "--max-5h", "5")
        assert t.load_config(C, state_dir=other)["max_5h"] == 5
    marker = t._epoch_path(C, path)
    before = marker.read_bytes() if marker.exists() else None
    audit = t.state_dir(C) / t.AUDIT
    reached = tmp_path / "reader-at-lock"
    reader = """
import fcntl, os, runpy, sys
from pathlib import Path
lock, ready, tool = map(Path, sys.argv[1:])
acquire = fcntl.flock
def observed(fd, flags):
    if os.path.samestat(os.fstat(fd), lock.stat()):
        ready.touch()
    return acquire(fd, flags)
fcntl.flock = observed
sys.argv = [str(tool), 'show', 'codex-task']
runpy.run_path(str(tool), run_name='__main__')
"""
    processes = []
    real_write = os.write

    def fail_after_reader_started(fd, raw):
        if not os.path.samestat(os.fstat(fd), audit.stat()):
            return real_write(fd, raw)
        # The live source has changed but the audit has not been committed yet.
        if op == "reset":
            assert not path.exists()
        else:
            assert json.loads(path.read_bytes())["codex_task"]["max_5h"] == 30
        proc = subprocess.Popen(
            [sys.executable, "-c", reader, path.parent / t.LOCK, reached, TOOL],
            env={**os.environ, "CODEX_TASK_STATE": str(other)}, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        processes.append(proc)
        deadline = time.monotonic() + 4
        while not reached.exists() and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(.01)
        assert reached.exists() and proc.poll() is None
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=.1)
        raise OSError("simulated audit failure")

    monkeypatch.setattr(os, "write", fail_after_reader_started)
    try:
        with pytest.raises(t.TransactionError) as exc:
            t.update_config(C, {"max_5h": 30}, reset=op == "reset")
        assert exc.value.status == "rolled_back"
        proc, = processes
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, stderr
    finally:
        for child in processes:
            if child.poll() is None:
                child.kill()
                child.wait()
    info = json.loads(stdout)[C]
    assert info["state"] == ("default" if op == "create" else "loaded")
    assert info["effective"]["max_5h"] == (40 if op == "create" else 5)
    if op == "create":
        assert not (other / t.SNAPSHOT).exists() and not marker.exists()
    else:
        assert marker.read_bytes() == before
        assert snapshot_payload(other / t.SNAPSHOT) == path.read_bytes()
        path.unlink()
        assert t.load_config(C, state_dir=other)["max_5h"] == 5


@pytest.mark.parametrize("name", [t.SNAPSHOT, t.LOCK, t.AUDIT, t.EPOCH_PREFIX + "custom"])
def test_metadata_alias_rejected_for_reads_and_writes(name, monkeypatch):
    state = t.state_dir(C)
    monkeypatch.setenv("CODEX_TASK_TUNABLES_FILE", str(state / name))
    path = put(C, max_5h=15)
    before = path.read_bytes()
    for command in ("show", "validate"):
        meta = json.loads(cli(command, C, success=command == "show").stdout)[C]
        assert meta["state"] == "rejected" and meta["warnings"] and meta["revision"] is None
    cli("set", C, "--max-day", "90", success=False)
    cli("reset", C, success=False)
    assert path.read_bytes() == before and list(state.iterdir()) == [path]
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("CODEX_TASK_TUNABLES_FILE", str(state / name.upper()))
    assert t.load_config(C)["tunables"]["state"] == "rejected"
    with pytest.raises(t.ConfigError, match="conflicts"):
        t.update_config(C, {"max_5h": 1})
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", [t.SNAPSHOT, t.AUDIT])
def test_metadata_hardlink_rejected_before_snapshot_refresh(name):
    path = put(A, max_5h=25)
    before = path.read_bytes()
    state = t.state_dir(A)
    t.ensure_directory(state)
    os.link(path, state / name)
    meta = t.load_config(A)["tunables"]
    assert meta["state"] == "rejected" and "inode" in str(meta["warnings"])
    for reset in (False, True):
        with pytest.raises(t.ConfigError, match="inode"):
            t.update_config(A, {"max_5h": 7}, reset=reset)
    assert path.read_bytes() == before and path.samefile(state / name)


def test_shared_config_state_directory_uses_one_lock(monkeypatch):
    monkeypatch.setenv("CODEX_TASK_TUNABLES_FILE", str(t.state_dir(C) / "live.json"))
    cli("set", C, "--max-5h", "4")
    assert json.loads(cli("show", C).stdout)[C]["effective"]["max_5h"] == 4
    cli("reset", C)
    assert not t.config_path(C).exists()


@pytest.mark.parametrize("location", ["source", "state"])
def test_lock_deadline_and_unsafe_lock_never_allow_unlocked_read(location):
    path = put(C, max_5h=3)
    assert t.load_config(C)["max_5h"] == 3
    lock = (path.parent if location == "source" else t.state_dir(C)) / t.LOCK
    with t.file_lock(lock), pytest.raises(TimeoutError):
        t.load_config(C, deadline=time.monotonic() + .05)
    lock.chmod(0o664)
    put(C, max_5h=23)
    with pytest.raises(t.ConfigSyncError):
        t.load_config(C)
    meta = json.loads(cli("show", C, success=False).stdout)[C]
    assert meta["state"] == "rejected" and meta["effective"] is None
    assert json.loads(snapshot_payload(t.state_dir(C) / t.SNAPSHOT))["codex_task"]["max_5h"] == 3


@pytest.mark.parametrize("mode", [0o555, 0o755])
@pytest.mark.parametrize("has_lock", [False, True])
def test_readonly_source_does_not_relax_limits(mode, has_lock, monkeypatch, tmp_path):
    path = put(C, max_5h=1)
    path.chmod(0o644)
    lock = path.parent / t.LOCK
    if has_lock:
        lock.touch()
        lock.chmod(0o644)
    # First run the administrator's readers with write access to the source.
    path.parent.chmod(0o755)
    before = {p: p.stat().st_mode for p in path.parent.iterdir()}
    for command in ("show", "validate"):
        assert json.loads(cli(command, C).stdout)[C]["effective"]["max_5h"] == 1
        assert {p: p.stat().st_mode for p in path.parent.iterdir()} == before
    monkeypatch.setenv("CODEX_TASK_STATE", str(tmp_path / "service"))
    path.parent.chmod(mode)
    parent = path.parent.stat()
    real_open, real_fstat = os.open, os.fstat
    opens = []

    # Mirror the root-owned source directory also when the test itself runs as root.
    uid = os.geteuid() or 1000
    monkeypatch.setattr(os, "geteuid", lambda: uid)

    def as_root(fd):
        st = real_fstat(fd)
        if os.path.samestat(parent, st):
            fields = list(st)
            fields[stat.ST_UID] = 0
            return os.stat_result(fields)
        return st

    def observe(name, flags, *args, dir_fd=None, **kwargs):
        if dir_fd is not None and os.path.samestat(parent, real_fstat(dir_fd)):
            opens.append((name, flags))
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                raise PermissionError(errno.EACCES, "test read-only directory")
            entry = path.parent / name
            if entry.exists() and not entry.stat().st_mode & 0o004:
                raise PermissionError(errno.EACCES, "root-only metadata")
        return real_open(name, flags, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "fstat", as_root)
    monkeypatch.setattr(os, "open", observe)
    try:
        cfg = t.load_config(C, deadline=time.monotonic() + 1)
        assert cfg["tunables"]["state"] == "loaded" and cfg["max_5h"] == 1
        assert snapshot_payload(t.state_dir(C) / t.SNAPSHOT) == path.read_bytes()
        assert lock.exists() == has_lock
        assert any(name == t.LOCK for name, _ in opens)
        assert not any(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) for _, flags in opens)
        with pytest.raises(PermissionError):
            t.update_config(C, {"max_5h": 40})
        path.write_bytes(b"bad")
        cfg = t.load_config(C)
        assert cfg["tunables"]["state"] == "degraded" and cfg["max_5h"] == 1
    finally:
        path.parent.chmod(0o700)


def test_source_lock_is_shared_and_read_only_even_with_writable_parent(monkeypatch):
    path = put(A, max_5h=1)
    lock = path.parent / t.LOCK
    lock.touch()
    lock.chmod(0o644)
    flock = fcntl.flock
    observed = []

    def probe(fd, operation):
        if os.path.samestat(lock.stat(), os.fstat(fd)):
            observed.append((fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, operation))
        return flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", probe)
    with lock.open("rb") as other_reader:
        flock(other_reader, fcntl.LOCK_SH)
        assert t.load_config(A, deadline=time.monotonic() + 1)["max_5h"] == 1
    assert observed == [(os.O_RDONLY, fcntl.LOCK_SH | fcntl.LOCK_NB)]
    t.update_config(A, {"max_5h": 2})
    assert observed[-1] == (os.O_WRONLY, fcntl.LOCK_EX)


def test_readonly_mount_only_allows_fallback_when_lock_missing(monkeypatch):
    path = put(C, max_5h=1)
    parent = path.parent.stat()
    real_open = os.open

    def readonly(name, flags, *args, dir_fd=None, **kwargs):
        if name == t.LOCK and os.path.samestat(parent, os.fstat(dir_fd)):
            if flags & os.O_CREAT:
                raise OSError(errno.EROFS, "read-only mount")
            if (path.parent / t.LOCK).exists():
                raise PermissionError(errno.EACCES, "inaccessible lock")
        return real_open(name, flags, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "open", readonly)
    assert t.load_config(C)["max_5h"] == 1
    assert list(path.parent.iterdir()) == [path]
    (path.parent / t.LOCK).touch(mode=0o600)
    with pytest.raises(t.ConfigSyncError):
        t.load_config(C)


def test_writable_preflight_does_not_create_or_truncate(tmp_path):
    path = tmp_path / "cooldown.json"
    with pytest.raises(FileNotFoundError):
        t.open_state_file(path, "r+")
    path.write_bytes(b"untouched")
    path.chmod(0o600)
    with t.open_state_file(path, "r+") as stream:
        assert stream.writable() and stream.read() == "untouched"
    assert path.read_bytes() == b"untouched"


@pytest.mark.parametrize("damage", ["fifo", "link", "mode", "malformed"])
def test_untrusted_reset_epoch_cannot_authorize_old_snapshot(damage, tmp_path):
    cli("set", A, "--max-5h", "8")
    path = t.config_path(A)
    assert t.load_config(A)["max_5h"] == 8
    marker = t._epoch_path(A, path)
    path.unlink()
    if damage == "fifo":
        marker.unlink()
        os.mkfifo(marker, 0o600)
    elif damage == "link":
        marker.symlink_to(marker.rename(tmp_path / "victim"))
    elif damage == "mode":
        marker.chmod(0o664)
    else:
        marker.write_text("private-malformed")
    meta = json.loads(cli("validate", A, success=False).stdout)[A]
    assert meta["state"] == "rejected" and meta["revision"] is None
    assert "private-malformed" not in str(meta)
    cli("set", A, "--max-day", "90", success=False)
    cli("reset", A, success=False)
    assert not path.exists() and (t.state_dir(A) / t.SNAPSHOT).is_file()


@pytest.mark.parametrize("source_mode,metadata_mode", [(0o755, 0o644), (0o700, 0o600)])
def test_writers_publish_only_shared_metadata(source_mode, metadata_mode, tmp_path):
    path = put(C, max_5h=5)
    path.chmod(0o644)
    path.parent.chmod(source_mode)
    marker = t._epoch_path(C, path)
    lock = path.parent / t.LOCK
    state = t.state_dir(C)
    for operation in ("set", "reset"):
        if operation == "set":
            t.update_config(C, {"max_5h": 1})
            assert stat.S_IMODE(path.stat().st_mode) == metadata_mode
            assert all(stat.S_IMODE(p.stat().st_mode) == metadata_mode for p in (lock, marker))
            assert stat.S_IMODE((state / t.SNAPSHOT).stat().st_mode) == 0o600
            assert t.load_config(C, tmp_path / "service")["max_5h"] == 1
            # Simulate legacy administrator-created private metadata.
            lock.chmod(0o600)
            marker.chmod(0o600)
            t.update_config(C, {"max_5h": 2})
        else:
            t.update_config(C, {}, reset=True)
            assert t.load_config(C, tmp_path / "service")["tunables"]["state"] == "default"
        assert all(stat.S_IMODE(p.stat().st_mode) == metadata_mode for p in (lock, marker))
        assert all(stat.S_IMODE((state / name).stat().st_mode) == 0o600 for name in (t.LOCK, t.AUDIT))


def test_inaccessible_epoch_never_restores_default_limit(monkeypatch):
    path = put(C, max_5h=1)
    t.update_config(C, {"max_5h": 1})
    marker = t._epoch_path(C, path)
    real_open = os.open

    def deny_epoch(name, *args, **kwargs):
        if name == marker.name:
            raise PermissionError("inaccessible private metadata")
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_epoch)
    with pytest.raises(t.ConfigSyncError, match="reset epoch"):
        t.load_config(C)
    assert snapshot_payload(t.state_dir(C) / t.SNAPSHOT) == path.read_bytes()


def test_reader_never_creates_source_metadata_in_shared_state_directory(monkeypatch):
    state = t.state_dir(A)
    monkeypatch.setenv("AGY_TASK_TUNABLES_FILE", str(state / "live.json"))
    path = put(A, max_5h=3)
    assert t.load_config(A)["max_5h"] == 3
    assert set(state.iterdir()) == {path, state / t.SNAPSHOT}


@pytest.mark.parametrize("reset", [False, True])
def test_first_writer_after_lockless_open_cannot_leak_before_audit(reset, tmp_path, monkeypatch):
    path = put(C, max_5h=1)
    original = path.read_bytes()
    lock = path.parent / t.LOCK
    other = tmp_path / "service"
    ready, retry = Event(), Event()
    read, flock = t._read, fcntl.flock
    reads = []

    def fail_audit(fd, data):
        ready.set()  # The new file/epoch is visible but not committed.
        assert retry.wait(3) and not (other / t.SNAPSHOT).exists()
        raise OSError("simulated audit failure")

    def observe(fd, flags):
        if flags & fcntl.LOCK_SH and os.path.samestat(os.fstat(fd), lock.stat()):
            retry.set()
        return flock(fd, flags)

    with ThreadPoolExecutor(max_workers=1) as pool:
        def first_read(entry):
            if not reads:
                assert not lock.exists()
                reads.append(pool.submit(t.update_config, C, {"max_5h": 30}, reset=reset))
                assert ready.wait(3)
                assert path.exists() != reset
                if not reset:
                    assert json.loads(path.read_bytes())["codex_task"]["max_5h"] == 30
            else:
                reads.append(None)
            return read(entry)

        monkeypatch.setattr(t, "_read", first_read)
        monkeypatch.setattr(os, "write", fail_audit)
        monkeypatch.setattr(fcntl, "flock", observe)
        cfg = t.load_config(C, state_dir=other, deadline=time.monotonic() + 5)
        with pytest.raises(t.TransactionError) as exc:
            reads[0].result(timeout=3)
    assert exc.value.status == "rolled_back"
    assert len(reads) == 2 and retry.is_set()
    assert cfg["max_5h"] == 1 and cfg["tunables"]["state"] == "loaded"
    assert snapshot_payload(other / t.SNAPSHOT) == path.read_bytes() == original


def test_lockless_reader_detects_new_epoch_without_lock(monkeypatch):
    path = put(A, max_5h=1)
    marker = t._epoch_path(A, path)
    read = t._read

    def inject_epoch(entry):
        raw = read(entry)
        t.atomic_json(marker, "a" * 32)
        return raw

    monkeypatch.setattr(t, "_read", inject_epoch)
    with pytest.raises(t.ConfigSyncError):
        t.load_config(A)
    assert not (t.state_dir(A) / t.SNAPSHOT).exists()
    assert not (path.parent / t.LOCK).exists()
