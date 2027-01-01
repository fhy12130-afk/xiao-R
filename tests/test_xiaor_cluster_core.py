"""Control-plane regression tests. Use private worker homes, databases and fake services."""

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

CLUSTER = Path(__file__).resolve().parents[1] / "xiaor-cluster"
PLANE = CLUSTER / "control-plane"
ROLES = CLUSTER / "worker-roles"
ROUTER = CLUSTER / "router-core"


def load_script(relative):
    path = CLUSTER / relative
    loader = importlib.machinery.SourceFileLoader(path.stem.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _guard_paths(home):
    return {
        "AGY_TASK_STATE": str(home / ".local/state/agy-task"),
        "CODEX_TASK_STATE": str(home / ".local/state/codex-task"),
    }


def _isolate_guards(home, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("AGY_", "CODEX_TASK_")):
            monkeypatch.delenv(key)
    for key, value in _guard_paths(home).items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    _isolate_guards(tmp_path, monkeypatch)
    for key in ("HOME", "AGENTS", "XIAOR_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XIAOR_CONFIG", str(tmp_path / "xiaor.yaml"))
    monkeypatch.setenv("XIAOR_STATE_DIR", str(tmp_path / "router/state"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.syspath_prepend(str(ROUTER))


@pytest.fixture
def worker(tmp_path):
    path = tmp_path / "workers/demo"
    (path / "ctx/claude").mkdir(parents=True)
    (path / "worker.env").write_text("export WORKER_NAME=demo\n")
    return path


def agentctl(*args):
    result = subprocess.run(
        [sys.executable, PLANE / "agentctl", *args], check=False, capture_output=True, text=True, timeout=15
    )
    return result.returncode, json.loads(result.stdout)


@pytest.mark.parametrize("args", [(), ("",), ("..",), ("bad/name",), (".",), ("unregistered",), ("link",)])
def test_delworker_rejects_invalid_target(tmp_path, worker, args):
    (worker.parent / "link").symlink_to(worker, target_is_directory=True)
    (worker.parent / "unregistered").mkdir()
    code, output = agentctl("delworker", *args)
    assert code and output["ok"] is False
    assert (worker / "worker.env").is_file()


def test_renameworker_keeps_all_entries(tmp_path, worker):
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", "--bare", "--shared", str(CLUSTER.parent), repo], check=True)
    subprocess.run(
        ["git", "-C", repo, "worktree", "add", "--quiet", "-b", worker.name, worker / "tree", "HEAD"],
        check=True,
    )
    entries = ["sched/PAUSE", "sched/review/request.json", "PAUSE", ".custom", "extra/note"]
    for name in entries:
        path = worker / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    for invalid in ("../elsewhere", worker.name):
        assert agentctl("renameworker", worker.name, invalid)[0]
    code, response = agentctl("renameworker", worker.name, "renamed")
    assert (code, response["ok"]) == (0, True), response
    renamed = worker.parent / "renamed"
    assert all((renamed / name).read_text() == name for name in entries)
    assert not worker.exists()
    assert (
        subprocess.check_output(
            ["git", "-C", renamed / "tree", "branch", "--show-current"], text=True
        ).strip()
        == "renamed"
    )


@pytest.mark.parametrize("skill", ["../escape", "a/b", r"a\b", ".secret", "", "linked", "bad..name"])
def test_skills_only_change_real_children(tmp_path, worker, skill):
    skills = worker / "ctx/claude/skills"
    skills.mkdir()
    (skills / "linked").symlink_to(tmp_path)
    for op in ("skill-add", "skill-del"):
        rc, reply = agentctl("config", op, worker.name, skill)
        assert rc and reply["ok"] is False
    assert not (tmp_path / "SKILL.md").exists()
    assert (skills / "linked").is_symlink()


def test_safe_skill_lifecycle(worker):
    assert agentctl("config", "skill-add", worker.name, "unit-1")[0] == 0
    assert (worker / "ctx/claude/skills/unit-1/SKILL.md").is_file()
    assert agentctl("config", "skill-del", worker.name, "unit-1")[0] == 0
    assert not (worker / "ctx/claude/skills/unit-1").exists()


def test_model_validation_preserves_previous_value(worker):
    model = "registry/alias:model-v2@2026"
    assert agentctl("config", "model", worker.name, model)[0] == 0
    path = worker / "worker.env"
    original = path.read_text()
    assert f"export WORKER_MODEL={model}" in original
    for bad in ("model name", "name\nother", "name;other", "name$", "m" * 129):
        rc, reply = agentctl("config", "model", worker.name, bad)
        assert rc and reply["ok"] is False
        assert path.read_text() == original
    assert agentctl("config", "model", worker.name, "")[0] == 0
    assert "WORKER_MODEL" not in path.read_text()


@pytest.mark.parametrize("window", [1000, None])
def test_codex_transcript_and_session_lookup(worker, window):
    ctl = load_script("control-plane/agentctl")
    cfg = worker / "ctx/codex"
    sessions = cfg / "sessions"
    sessions.mkdir(parents=True)
    path = sessions / "one.jsonl"
    usage = {
        "last_token_usage": {"input_tokens": 120, "cached_input_tokens": 80},
        "total_token_usage": {"input_tokens": 870},
    }
    if window:
        usage["model_context_window"] = window

    def event(info):
        return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}

    rows = [{"type": "session_meta"}, event({"last_token_usage": {"input_tokens": 40}}), event(usage)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert ctl.find_session_file("demo", str(cfg), "one", "codex") == str(path)
    assert agentctl("checkpoints", "demo", "one")[0] == 0
    for reply in (
        ctl.session_meta(str(path)),
        agentctl("transcript", "demo", "one")[1],
        agentctl("transcript", "demo")[1],
    ):
        assert reply["tokens"] == 120
        assert reply["model_context_window"] == window
        if window:
            assert reply["percent"] == 12.0
        else:
            assert reply["percent"] is None or reply["percent"] < 0
    for op in ("transcript", "checkpoints"):
        rc, reply = agentctl(op, "demo", "missing")
        assert rc and reply == {"ok": False, "error": "no such session", "code": "SESSION_NOT_FOUND"}


def test_quiet_queue_multiprocess_migration_and_delivery(tmp_path):
    database = tmp_path / "queue.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE settings(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
        db.execute("INSERT INTO settings VALUES ('self-pending',?)", (json.dumps(["old"]),))
    runner = """
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
import alwayson
db = sqlite3.connect(sys.argv[2], timeout=10)
alwayson.initialize(db)
if sys.argv[3] == 'enqueue':
    alwayson._quiet_now = lambda: True
    for n in range(15):
        alwayson.queue_or_push(db, f'{sys.argv[4]}-{n}')
else:
    alwayson._quiet_now = lambda: False
    def deliver(msg):
        with open(sys.argv[4], "a") as output:
            print(msg, file=output)
    alwayson._push_wechat = deliver
    alwayson.flush_pending(db)
"""

    def batch(action, values):
        jobs = [
            subprocess.Popen(
                [sys.executable, "-c", runner, str(ROUTER), database, action, str(v)],
                stderr=subprocess.PIPE,
                text=True,
            )
            for v in values
        ]
        for job in jobs:
            _, err = job.communicate(timeout=30)
            assert job.returncode == 0, err

    batch("enqueue", range(4))
    log = tmp_path / "delivered"
    batch("flush", [log] * 3)
    messages = log.read_text().splitlines()
    expected = {"old"} | {f"{i}-{j}" for i in range(4) for j in range(15)}
    assert len(messages) == len(expected) and set(messages) == expected
    with sqlite3.connect(database) as db:
        assert not db.execute("SELECT 1 FROM settings WHERE k='self-pending'").fetchone()
        assert not db.execute("SELECT 1 FROM pending_messages WHERE status!='sent'").fetchone()


def test_quiet_queue_retries_delivery(monkeypatch):
    import alwayson

    db = sqlite3.connect(":memory:")
    alwayson.initialize(db)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: True)
    alwayson.queue_or_push(db, "retry")
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)

    def offline(_):
        raise OSError("offline")

    monkeypatch.setattr(alwayson, "_push_wechat", offline)
    with pytest.raises(OSError):
        alwayson.flush_pending(db)
    deliveries = []
    monkeypatch.setattr(alwayson, "_push_wechat", deliveries.append)
    alwayson.flush_pending(db)
    assert deliveries == ["retry"]


def write_json(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content))


def test_review_gate_dry_has_no_side_effects(tmp_path):
    base = tmp_path / "workers/ml-train"
    sched = base / "sched"
    reviews = sched / "review"
    for name, gate in (("health", "H"), ("experiment", "A"), ("health-manual", "H")):
        review = reviews / name
        binding = {"gate": gate, "group": "exp", "sig": "params", "code_fp": "code"}
        write_json(review / "req.json", {"gate": gate, "binding": binding})
        write_json(review / "claude.json", {"verdict": "pass", "binding": binding})
        write_json(review / "executor_response.json", {})
        if name.endswith("manual"):
            write_json(review / "decision.json", {"status": "pending_user", "gate": gate})
            (review / "user.txt").write_text("approve\n")
    hook = base / "tree/roles/safe_q.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n")
    script = ROLES / "ml-train/review_gate.py"
    for ticket in ("health", "health-manual"):
        (sched / "HOLD_NEW_AUTODL").write_text(f"{ticket}: hold\n")

        def snapshot():
            return {
                p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")
            }

        before = snapshot()
        out = subprocess.run([sys.executable, script, "--dry"], capture_output=True, text=True, check=True)
        assert not out.stderr
        assert "[dry] remove" in out.stdout and "approve-from-review" in out.stdout
        assert snapshot() == before


def test_approval_binds_gate_group_args_and_code(tmp_path):
    q = load_script("worker-roles/ml-train/safe_q.py")
    review_gate = load_script("worker-roles/ml-train/review_gate.py")
    train = Path(q.T) / "r0_peng/train.py"
    train.parent.mkdir(parents=True)
    train.write_text("epochs = 10\n")
    review = Path(q.REV) / "r1"
    decision = review / "decision.json"
    args = SimpleNamespace(
        name="experiment_s0",
        train_args=["--epochs", "3", "--seed", "0"],
        review="r1",
        host="test",
        cards=1,
        dry=True,
    )
    binding = q.current_binding(args.name, args.train_args)
    for data in ({}, {"status": "approved"}, {"status": "pending", "binding": binding}):
        write_json(decision, data)
        assert q.cmd_add(args) == 3
    decision.unlink()
    write_json(review / "req.json", {"gate": "A", "binding": binding, "by": "selftest"})
    write_json(review / "claude.json", {"verdict": "pass", "binding": binding})
    review_gate.tick(str(review))
    assert json.loads(decision.read_text())["binding"] == binding
    assert q.cmd_add(args) == 0
    args.name = "experiment_s2"
    args.train_args[-1] = "2"
    assert q.cmd_add(args) == 0
    args.name = "other"
    assert q.cmd_add(args) == 3
    args.name = "experiment_s2"
    args.train_args[1] = "7"
    assert q.cmd_add(args) == 3
    args.train_args[1] = "3"
    train.write_text("epochs = 20\n")
    assert q.cmd_add(args) == 3


def test_world_state_hosts_are_opt_in(tmp_path, monkeypatch):
    world = load_script("control-plane/world-state")
    for var in ("XIAOR_NAS_HOST", "XIAOR_WIN_HOST"):
        monkeypatch.delenv(var, raising=False)
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="offline")

    monkeypatch.setattr(world.subprocess, "run", run)
    hpc = world.probe_hpc()
    assert calls == []
    assert hpc["nas"]["configured"] is False and hpc["dell_4080"]["configured"] is False
    assert world.render_md({"hpc": hpc}, "hpc").count("未配置") == 2
    (tmp_path / "xiaor.yaml").write_text("world_state:\n  nas_host: nas-lab\n  win_host: win-lab\n")
    monkeypatch.setenv("XIAOR_WIN_HOST", "win-override")
    state = world.probe_hpc()
    assert any("nas-lab" in cmd for cmd in calls)
    assert any("win-override" in cmd for cmd in calls)
    assert all("win-lab" not in cmd for cmd in calls)
    assert state["nas"]["error"] and state["dell_4080"]["error"]


def test_world_state_refresh_survives_one_failed_probe_and_bad_cache(tmp_path, monkeypatch):
    world = load_script("control-plane/world-state")
    (tmp_path / "board").mkdir()
    Path(world.JSON_OUT).write_text("[]")
    for key in ("gpu", "hpc", "infra", "workers", "research"):
        monkeypatch.setattr(world, "probe_" + key, dict)

    def offline():
        raise RuntimeError("probe offline")

    monkeypatch.setattr(world, "probe_gpu", offline)
    models = {"codex_sub": {"can_launch": False, "max_5h": 9}}
    monkeypatch.setattr(world, "probe_models", lambda: models)
    state = world.load_or_refresh()
    assert state["gpu"] == {"error": "probe offline"}
    assert state["models"] == models
    assert json.loads(Path(world.JSON_OUT).read_bytes()) == state
    monkeypatch.setattr(world, "refresh", offline)
    assert world.load_or_refresh() == state


def test_world_state_reports_probe_errors(monkeypatch):
    world = load_script("control-plane/world-state")
    monkeypatch.setitem(sys.modules, "router_core", SimpleNamespace(systems=list))
    monkeypatch.setattr(
        world.subprocess,
        "run",
        lambda *args, **kw: SimpleNamespace(stdout="active\n" * 8, stderr="", returncode=0),
    )
    assert world.probe_infra()["mem_sync"] == {}
    for state in (
        {"infra": {"error": "permission denied"}},
        {"infra": {"beszel_hosts": [{"error": "offline"}]}},
        {"infra": {"services": {"error": "offline"}}},
        {"workers": {"error": "permission denied"}},
    ):
        summary = world.render_md(state, "all")
        assert "offline" in summary or "permission denied" in summary
        assert "全在线" not in summary and "全部正常" not in summary


def test_overseer_ignore_note(tmp_path, monkeypatch):
    mod = load_script("worker-roles/overseer/run_gemini.py")
    monkeypatch.delenv("XIAOR_OVERSEER_IGNORE_NOTE", raising=False)
    assert "设备" in mod.ignore_note()
    (tmp_path / "xiaor.yaml").write_text("overseer:\n  ignore_note: local schedule\n")
    assert mod.ignore_note() == "local schedule"
    monkeypatch.setenv("XIAOR_OVERSEER_IGNORE_NOTE", "custom note")
    assert mod.ignore_note() == "custom note"


def test_gemini_cooldown_preserves_deadline_and_error_boundary(tmp_path):
    agy = load_script("control-plane/agy-task")
    ctl = load_script("control-plane/agentctl")
    Path(agy.STATE).mkdir(mode=0o700, parents=True)
    first = agy.set_cooldown("long", "Resets in 3h")
    assert ctl._agy_set_cooldown("short", "")["until"] == first["until"]
    assert agy.set_cooldown("short", "Resets in 5m")["until"] == first["until"]
    cutoff = time.time() - 5
    write_json(Path(agy.COOLDOWN_FILE), {"until": cutoff})
    for delta in (-5, -4, -3, 1):
        agy.append_usage({"ts": cutoff + delta, "status": "error"})
    assert agy.recent_batch_errors(cutoff) == ctl._agy_recent_consec_errors() == 1


@pytest.mark.parametrize("fault", ["locked", "unsafe"])
def test_agentctl_cooldown_write_failure_preserves_result_and_usage(tmp_path, worker, monkeypatch, fault):
    import fcntl

    (worker / "tree").mkdir()
    state = Path(os.environ["AGY_TASK_STATE"])
    state.mkdir(mode=0o700, parents=True)
    lock = state / "cooldown.json.lock"
    binary = tmp_path / "opt/bin/agy"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        "#!/usr/bin/env python3\nimport os, sys\nfrom pathlib import Path\n"
        "if os.environ['FAULT'] == 'unsafe':\n"
        "    (Path(os.environ['AGY_TASK_STATE']) / 'cooldown.json.lock').chmod(0o664)\n"
        "print('{\"event\":\"result\",\"result\":{\"status\":\"ERROR\",\"error\":{\"code\":429}}}')\n"
        "sys.exit(9)\n"
    )
    binary.chmod(0o755)
    monkeypatch.setenv("AGY_QUOTA_GUARD_DISABLE", "1")
    monkeypatch.setenv("AGY_EXEC_TIMEOUT", "2")
    monkeypatch.setenv("FAULT", fault)
    lock.touch(mode=0o600)
    with lock.open("a") as stream:
        if fault == "locked":
            fcntl.flock(stream, fcntl.LOCK_EX)
        result = subprocess.run([sys.executable, PLANE / "agentctl", "send", worker.name, "--model", "gemini-test"],
                                input="offline", text=True, capture_output=True, check=False, timeout=8)
    assert result.returncode == 9, result.stderr
    assert json.loads(result.stdout)["result"]["error"]["code"] == 429
    assert "warning:" in result.stderr and str(state) not in result.stderr
    assert not (state / "cooldown.json").exists()
    assert json.loads((state / "usage.jsonl").read_text())["status"] == "cooldown"
    assert json.loads((state / "inflight.json").read_text()) == {}


def test_resume_reservation_and_cancel(tmp_path):
    """Two simultaneous CLI requests and a synchronous stop, using fake systemd."""
    from concurrent.futures import ThreadPoolExecutor

    agentctl = PLANE / "agentctl"
    worker = tmp_path / "workers" / "sample"
    worker.mkdir(parents=True)
    (worker / "worker.env").touch()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launch = fake_bin / "systemd-run"
    launch.write_text("#!/bin/sh\nsleep 0.2\n")
    launch.chmod(0o755)
    stop = fake_bin / "systemctl"
    stop.write_text('#!/bin/sh\n[ "$1" = "--user" ] && [ "$2" = stop ] && [ -f "$AGENTS/allow-stop" ]\n')
    stop.chmod(0o755)
    env = dict(
        os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", AGENTS=str(tmp_path), XIAOR_HOME=str(tmp_path)
    )

    def call(*args):
        return subprocess.run(
            [sys.executable, agentctl, *args],
            check=False, env=env,
            input="continue",
            capture_output=True,
            text=True,
            timeout=15,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call, "start", "sample", "--resume", "same-session") for _ in range(2)]
        results = [f.result() for f in futures]
    assert sorted(r.returncode for r in results) == [0, 1]
    (job,) = (tmp_path / "jobs").iterdir()
    assert json.loads(next(r.stdout for r in results if r.returncode == 0))["job"] == job.name
    assert call("cancel", job.name).returncode != 0
    assert not (job / "cancelled").exists()
    (tmp_path / "allow-stop").touch()
    assert call("cancel", job.name).returncode == 0
    assert (job / "cancelled").is_file()


def test_wnew_branch_conflict_cleans_only_new_worker(tmp_path):

    wnew = PLANE / "wnew"
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").touch()
    fake_git = tmp_path / "git"
    fake_git.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$AGENTS/git-args"\nexit 128\n')
    fake_git.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        AGENTS=str(tmp_path),
        XIAOR_HOME=str(tmp_path),
        PATH=f"{tmp_path}:{os.environ['PATH']}",
    )
    env.pop("CODEX_BASE_URL", None)
    result = subprocess.run(["bash", wnew, "sample", "codex"], check=False, env=env, capture_output=True)
    assert result.returncode != 0
    assert not (tmp_path / "workers/sample").exists()
    args = (tmp_path / "git-args").read_text().splitlines()
    assert "-b" in args and "-B" not in args
    existing = tmp_path / "workers" / "sample"
    existing.mkdir()
    (existing / "kept").touch()
    assert subprocess.run(["bash", wnew, "sample", "codex"], check=False, env=env, capture_output=True).returncode
    assert (existing / "kept").exists()


@pytest.fixture
def router_db(tmp_path, monkeypatch):
    import router_core as core

    monkeypatch.setattr(core, "STATE", tmp_path / "state")
    monkeypatch.setattr(core, "ROOT", tmp_path)
    connection = core.db()
    try:
        yield core, connection
    finally:
        connection.close()


def test_wechat_retries_saved_reply_once(router_db, tmp_path, monkeypatch):
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core, "wechat_log", lambda *args, **kwargs: None)
    monkeypatch.setenv("ROUTER_DEFERRED", "1")
    (queue / "pending").mkdir(parents=True)
    (queue / "pending" / "msg.json").write_text(json.dumps({"id": "msg", "text": "count"}))
    calls = []
    reply = "saved reply " * 500

    def handle(*args):
        calls.append("handle")
        return reply

    def offline(text):
        raise ConnectionError("offline")

    monkeypatch.setattr(core, "handle", handle)
    monkeypatch.setattr(core.alwayson, "_push_wechat", offline)
    core.run_wechat_queue(c)
    assert not (queue / "done" / "msg.json").exists()
    assert json.loads((queue / "processing" / "msg.json").read_text())["reply"] == reply.strip()
    monkeypatch.setattr(core.alwayson, "_push_wechat", calls.append)
    core.run_wechat_queue(c)
    assert calls == ["handle", reply.strip()]
    assert json.loads((queue / "done" / "msg.json").read_text())["sent"] == "ok"


def test_dispatch_rejection_reopens_event_and_phone_choice(router_db, monkeypatch):
    import mobile

    core, c = router_db
    monkeypatch.setattr(core, "workers", lambda: ["worker"])
    event = core.record_event(c, "test", "worker", "background")
    with c:
        c.executemany(
            "insert into jobs(id,worker,origin) values(?,'worker','test')", [("a",), ("b",), ("c",)]
        )
        choice = c.execute(
            "insert into phone_choices(event,slot,owner) values(?,1,'worker')", (event,)
        ).lastrowid
    with pytest.raises(core.DispatchRejected):
        core.decide(c, event, "retry me")
    assert c.execute("select status from events where id=?", (event,)).fetchone()[0] == "open"
    item = {"id": choice, "event": event, "title": "t", "facts": "f", "advice": "a", "question": "q", "owner": "worker"}
    mobile.apply_choice(c, item, "retry me")
    assert c.execute("select state from phone_choices where id=?", (choice,)).fetchone()[0] == "open"


def test_auto_resolution_requires_exact_source_and_open_choice(router_db, monkeypatch):
    import decision_review as review

    core, c = router_db
    monkeypatch.setattr(core, "workers", lambda: ["worker"])
    event = core.record_event(c, "test", "worker", "background")
    with c:
        choice = c.execute(
            "insert into phone_choices(event,slot,owner) values(?,1,'worker')", (event,)
        ).lastrowid
    monkeypatch.setattr(review, "sources", lambda *args: {"board": "原始记录明确写着任务已完成"})
    response = {"verdict": "resolved", "source": "board", "quote": "任意伪造的引文", "reason": "有完成记录"}
    monkeypatch.setattr(review.mobile, "structured", lambda *args: response)
    review.verify_choice(c, choice, {"title": "t"})
    assert c.execute("select state from phone_choices").fetchone()[0] == "open"
    with c:
        c.execute("delete from decision_reviews")
    response["quote"] = "写着任务已完成"
    review.verify_choice(c, choice, {"title": "t"})
    review.close_resolved(c, {"id": choice, "event": event}, "second outcome")
    assert c.execute("select state from phone_choices").fetchone()[0] == "answered"
    receipts = c.execute("select evidence from case_receipts").fetchall()
    assert len(receipts) == 1 and response["quote"] in receipts[0][0]


def test_patrol_skips_replaced_owner_generation(router_db, tmp_path, monkeypatch):
    import patrol

    cfg = {"paths": {"workers_dir": str(tmp_path / "workers")}, "patrol": {"checks": {"deadlock_minutes": 0}}}
    lock = tmp_path / "workers/worker/sched/stale.lock"
    lock.mkdir(parents=True)
    owner = lock / "owner"
    owner.write_text("old")
    found = patrol._find_deadlocks(cfg, [])
    assert len(found) == 1
    replacement = lock / "new"
    replacement.write_text("new")
    os.replace(replacement, owner)
    monkeypatch.setattr(patrol, "_active_job_targets", lambda cfg: [])
    healed, _ = patrol._auto_heal_deadlocks(cfg, found, dry=False)
    assert not healed and owner.read_text() == "new"


@pytest.mark.parametrize("extra", [{}, {"checks": None}, {"checks": {}}, {"checks": ["invalid"]}])
def test_briefing_without_checks_reports_unknown_health(monkeypatch, capsys, extra):
    import patrol

    cfg = {"patrol": {"enabled": True}}
    snap = {
        "slot": "23:00", "now_str": "2026-01-02 23:00", "workers": [], "pending_reviews": [],
        "usage_24h": {"claude_cost_usd": 0, "gemini_runs": 0, "markdown": "无用量"},
        "timers": [], "live_md": "", "recent_patrol": [], **extra,
    }
    monkeypatch.setattr(patrol, "_collect_briefing_snapshot", lambda *args: snap)
    assert patrol.run_briefing(cfg, slot="23:00", dry=True, no_llm=True, as_json=True) == 0
    result = json.loads(capsys.readouterr().out)
    for field in ("headline", "wechat_text", "summary_md_preview"):
        assert "未获取巡检数据" in result[field]
        assert "整体平稳" not in result[field]


def test_briefing_offline_can_retry(router_db, tmp_path, monkeypatch):
    import patrol

    cfg = {"channels": {"wechat_enabled": True}, "patrol": {"enabled": True, "update_summary_md": False}}
    monkeypatch.setattr(patrol, "_state_dir", lambda cfg: tmp_path)
    monkeypatch.setattr(patrol, "_collect_briefing_snapshot", lambda *args: {})
    data = {"headline": "headline", "wechat_text": "msg", "board_line": "line", "summary_md": "summary"}
    monkeypatch.setattr(patrol, "_deterministic_briefing", lambda *args: data)
    monkeypatch.setattr(patrol, "_append_board", lambda *args: None)
    monkeypatch.setattr(patrol, "_append_history", lambda *args: None)

    def offline(*args, **kwargs):
        raise ConnectionError("offline")

    monkeypatch.setattr(patrol, "_push_via_alwayson", offline)
    assert patrol.run_briefing(cfg, slot="12:00", no_llm=True) == 1
    assert not patrol._load_state(cfg)["briefings_sent"]
    monkeypatch.setattr(patrol, "_push_via_alwayson", lambda *args, **kwargs: "sent")
    assert patrol.run_briefing(cfg, slot="12:00", no_llm=True) == 0
    assert len(patrol._load_state(cfg)["briefings_sent"]) == 1


def test_timer_launch_failure_not_running(router_db, tmp_path, monkeypatch):
    core, c = router_db
    with c:
        c.execute("insert into router_timers(due_at,note,kind,created_at) values(0,'wake','self',0)")

    def launch(cmd, *, check, timeout):
        assert cmd[0] == "systemd-run" and check
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(core.alwayson, "_quiet_now", lambda: True)
    monkeypatch.setattr(core.alwayson.xc, "resolve_path", lambda *args: tmp_path)
    monkeypatch.setattr(core.alwayson.subprocess, "run", launch)
    core.alwayson.fire_due_timers(c, core.record_event)
    assert c.execute("select status from router_timers").fetchone()[0] == "failed"


@pytest.mark.parametrize("swap", ["stable", "inode", "owner", "live"])
def test_overseer_rechecks_lock_before_removal(tmp_path, monkeypatch, swap):

    overseer = load_script("worker-roles/overseer/run_gemini.py")
    workers = tmp_path / "workers"
    lock = workers / "training" / "sched" / "archive.lock"
    lock.mkdir(parents=True)
    (lock / "owner").write_text("generation one")
    old = time.time() - 3600
    os.utime(lock, (old, old))
    monkeypatch.setattr(overseer, "WORKERS_DIR", str(workers))
    monkeypatch.setattr(overseer, "BOARD", str(tmp_path))
    jobs = []
    monkeypatch.setattr(overseer, "active_job_targets", lambda: jobs)
    monkeypatch.setattr(overseer, "check_router_wechat_delivery", lambda: None)
    monkeypatch.setattr(overseer, "sh", lambda *args, **kwargs: "")
    monkeypatch.setattr(overseer, "ignore_note", lambda: "")

    def finish_audit(*args, **kwargs):
        if swap == "inode":
            lock.rename(lock.with_name("prior"))
            lock.mkdir()
            os.utime(lock, (old, old))
        elif swap == "owner":
            (lock / "owner").write_text("generation two")
        elif swap == "live":
            jobs.append(("job", 42, "training", "archive"))
        data = {"has_alert": False, "deadlocks_to_clean": [str(lock)]}
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": data}))

    monkeypatch.setattr(overseer.subprocess, "run", finish_audit)
    assert overseer.run_patrol() == 0
    assert lock.exists() == (swap != "stable")


def test_blind_audit_exposes_only_question_and_evidence(tmp_path, monkeypatch):

    audit = load_script("control-plane/audit-gemini")
    review = tmp_path / "review"
    evidence = review / "evidence"
    evidence.mkdir(parents=True)
    (review / "req.json").write_text('{"proposed_answer":"executor-choice"}')
    (review / "gemini_task.md").write_text("What did the sensor record?")
    (evidence / "reading.txt").write_text("0.43")
    monkeypatch.setattr(sys, "argv", ["audit-gemini", str(review)])
    calls = []

    def fake_model(cmd, *, cwd, input, **kwargs):
        work = Path(cwd)
        assert Path(cmd[cmd.index("--cwd") + 1]) == work
        assert review not in work.parents and work != review
        assert {p.relative_to(work).as_posix() for p in work.rglob("*")} == {
            "gemini_task.md",
            "evidence",
            "evidence/reading.txt",
        }
        assert "executor-choice" not in input
        assert "--add-dir" not in cmd
        calls.append(work)
        return SimpleNamespace(stdout='{"ok":true,"data":{"verdict":"pass"}}', stderr="")

    monkeypatch.setattr(audit.subprocess, "run", fake_model)
    assert audit.main() == 0
    assert json.loads((review / "gemini.json").read_text())["verdict"] == "pass"
    assert len(calls) == 1 and not calls[0].exists()
    (evidence / "link").symlink_to(review / "req.json")
    assert audit.main() != 0
    assert len(calls) == 1
    assert json.loads((review / "gemini.json").read_text())["verdict"] == "unavailable"


@pytest.mark.parametrize("failure", ["worktree", "branch", "rmtree"])
def test_delworker_stops_on_first_failure(worker, monkeypatch, capsys, failure):
    ctl = load_script("control-plane/agentctl")
    (worker / "tree").mkdir()
    visited = []

    def run(cmd, **kwargs):
        action = next(key for key in ("status", "worktree", "show-ref", "branch") if key in cmd)
        visited.append(action)
        if action == failure:
            raise subprocess.CalledProcessError(1, cmd, stderr="git operation failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def remove(path):
        assert Path(path) == worker and failure == "rmtree"
        visited.append("rmtree")
        raise PermissionError("unavailable")

    monkeypatch.setattr(ctl.subprocess, "run", run)
    monkeypatch.setattr(ctl.shutil, "rmtree", remove)
    assert ctl.cmd_delworker([worker.name]) != 0
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert visited[-1] == failure and (worker / "worker.env").exists()


def test_rename_move_failure_keeps_source(worker, monkeypatch, capsys):
    ctl = load_script("control-plane/agentctl")
    (worker / "tree").mkdir()
    state = worker / "sched/PAUSE"
    state.parent.mkdir()
    state.write_text("pending")
    dest = worker.with_name("renamed")

    def run(cmd, **kwargs):
        if "show-ref" in cmd:
            return SimpleNamespace(returncode=1)
        if "worktree" in cmd:
            (worker / "tree").rename(dest / "tree")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    rename = os.rename

    def move(src, dst):
        if Path(src) == state.parent:
            raise OSError("move interrupted")
        return rename(src, dst)

    monkeypatch.setattr(ctl.subprocess, "run", run)
    monkeypatch.setattr(ctl.os, "rename", move)
    assert ctl.cmd_renameworker([worker.name, dest.name]) != 0
    assert json.loads(capsys.readouterr().out)["error"] == "move interrupted"
    assert state.read_text() == "pending"


@pytest.mark.parametrize(
    ("entry", "mode"), [("router", "terminal"), ("router-event", "event"), ("weclaw-bridge.py", "wechat")]
)
def test_wrappers_respect_configured_root(tmp_path, entry, mode):
    for variable in ("AGENTS", "XIAOR_HOME"):
        root = tmp_path / ("root with spaces " + variable)
        core = root / "router/core/router_core.py"
        core.parent.mkdir(parents=True)
        core.write_text("import sys\nprint(sys.argv[1])\n")
        env = dict(os.environ, AGENTS=str(tmp_path / "unused"))
        env.pop("XIAOR_HOME", None)
        env[variable] = str(root)
        cmd = [sys.executable if entry.endswith(".py") else "sh", PLANE / entry]
        assert subprocess.check_output(cmd, text=True, env=env).strip() == mode


def test_delayed_unit_keeps_sid_reserved_and_cancel_releases(tmp_path, monkeypatch):
    ctl = load_script("control-plane/agentctl")
    jid = "20261210-123456-aabbcc"
    job = tmp_path / "jobs" / jid
    job.mkdir(parents=True)
    (job / "unit").touch()
    (job / "meta.json").write_text("{}")
    os.utime(job / "meta.json", (1, 1))

    def show(state):
        monkeypatch.setattr(
            ctl.subprocess,
            "run",
            lambda *a, **kw: SimpleNamespace(returncode=1, stdout=state, stderr="unit not loaded"),
        )

    show("LoadState=loaded\nActiveState=inactive\nJob=123")
    assert ctl.job_state(jid) == "running"
    show("LoadState=not-found\nActiveState=inactive\nJob=")
    assert ctl.job_state(jid) == "failed"
    (job / "launch-unknown").touch()
    assert ctl.job_state(jid) == "running"
    assert ctl.cmd_cancel([jid]) == 0
    assert ctl.job_state(jid) == "cancelled"


def test_delworker_rejects_symlinked_registry(tmp_path, worker):
    registry = worker.parent.rename(tmp_path / "external")
    worker.parent.symlink_to(registry, target_is_directory=True)
    rc, reply = agentctl("delworker", worker.name, "--force")
    assert rc and reply["ok"] is False
    assert (registry / worker.name / "worker.env").is_file()


def test_codex_latest_total_includes_output_but_excludes_other_turns():
    ctl = load_script("control-plane/agentctl")
    info = {
        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 90, "total_tokens": 130},
        "total_token_usage": {"total_tokens": 9000},
        "model_context_window": 1000,
    }
    result = ctl.codex_context([{"type": "event_msg", "payload": {"type": "token_count", "info": info}}])
    assert result == {"tokens": 130, "percent": 13.0, "model_context_window": 1000}


def test_wrun_rejects_invalid_legacy_model_before_launch(worker):
    (worker / "worker.env").write_text("export WORKER_MODEL=legacy value\n")
    result = subprocess.run(["bash", PLANE / "wrun", worker.name, "status"], check=False, capture_output=True, text=True)
    assert result.returncode and "WORKER_MODEL" in result.stderr


def test_agentctl_transient_unit_uses_resolved_cluster_environment(tmp_path, worker, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "args"
    fake = bin_dir / "systemd-run"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
    fake.chmod(0o755)
    config = tmp_path / "custom config.yaml"
    monkeypatch.setenv("CAPTURE", str(capture))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("XIAOR_CONFIG", str(config))
    monkeypatch.setenv("AGENTS", str(tmp_path / "overridden"))
    assert agentctl("start", worker.name)[0] == 0
    argv = capture.read_text().splitlines()
    assert {
        f"--setenv=XIAOR_HOME={tmp_path}", f"--setenv=AGENTS={tmp_path}", f"--setenv=XIAOR_CONFIG={config}",
        f"--setenv=AGY_TASK_STATE={tmp_path}/.local/state/agy-task",
        f"--setenv=AGY_TASK_TUNABLES_FILE={tmp_path}/router/tunables/agy-task.json",
    }.issubset(argv[:argv.index("_run")])


def test_agentctl_unit_passes_only_valid_live_agy_overrides(tmp_path, worker, monkeypatch, capsys):
    import io

    monkeypatch.chdir(tmp_path)
    state = tmp_path / "worker state"
    settings = tmp_path / "settings" / "custom limits.json"
    settings.parent.mkdir(mode=0o700)
    settings.write_text(json.dumps({"version": 1, "agy_task": {"max_day": 20, "max_5h": 15}}))
    settings.chmod(0o600)
    valid = {
        "AGY_WEEKLY_MIN_FRAC": "0.15", "AGY_LOCK_ENABLED": "1",
        "AGY_EXEC_TIMEOUT": "48", "AGY_TOOL_STALL_SEC": "9",
        "AGY_TASK_MAX_DAY_INTERACTIVE": "180", "AGY_TASK_MAX_5H_INTERACTIVE": "0",
        "AGY_TASK_MAX_DAY_SELFTASK": "80", "AGY_TASK_MAX_5H_SELFTASK": "50",
        "AGY_TASK_MAX_5H_XIAOR_BG": "51", "AGY_TASK_MAX_DAY_XIAOR_BG": "230", "AGY_BATCH_PACING_SEC": "7.5",
    }
    for key, value in {
        "AGY_TASK_STATE": "~/worker state", "AGY_TASK_TUNABLES_FILE": "settings/custom limits.json",
        **valid,
        "AGY_TASK_MAX_DAY": "bad-input", "AGY_TASK_MAX_5H": "21",  # exceeds JSON max_day
        "AGY_ALLOW_TEST_PACING": "1", "AGY_QUOTA_GUARD_DISABLE": "1",
        "AGY_PRIVATE": "sensitive-value", "CODEX_TASK_MAX_5H": "44",
    }.items():
        monkeypatch.setenv(key, value)
    ctl = load_script("control-plane/agentctl")
    calls = []

    def launch(cmd, **kwargs):
        assert cmd[0] == "systemd-run"
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ctl.subprocess, "run", launch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("offline"))
    assert ctl.cmd_start([worker.name, "--model", "gemini-test"]) == 0
    sent = dict(arg.removeprefix("--setenv=").split("=", 1) for arg in calls[0] if arg.startswith("--setenv="))
    assert {k: v for k, v in sent.items() if k.startswith(("AGY_", "CODEX_TASK_"))} == {
        "AGY_TASK_STATE": str(state), "AGY_TASK_TUNABLES_FILE": str(settings), **valid,
    }
    assert all("sensitive-value" not in arg and "bad-input" not in arg for arg in calls[0])
    warning = capsys.readouterr().err
    assert "AGY_TASK_MAX_DAY" in warning and "bad-input" not in warning
    # A unit with a fresh environment and a different cwd still sees the
    # same regular file, state directory and effective limits.
    with monkeypatch.context() as unit:
        _isolate_guards(tmp_path, unit)
        unit.chdir(worker)
        for key, value in sent.items():
            unit.setenv(key, value)
        background = load_script("control-plane/agentctl")
        assert background.AGY_STATE == str(state)
        assert background._agy_lock_enabled() and background.guard.WEEKLY_MIN_FRAC == 0.15
        assert (background.AGY_EXEC_TIMEOUT, background.AGY_TOOL_STALL_SEC) == (48, 9)
        cfg = background.guard.load_agy_config()
        assert cfg["max_5h"] == 15 and cfg["max_day"] == 20
        assert cfg["interactive_max_5h"] == 0 and cfg["batch_pacing_sec"] == 7.5
    monkeypatch.setenv("AGY_BATCH_PACING_SEC", "0")
    assert "AGY_BATCH_PACING_SEC" not in ctl._agy_unit_env()


@pytest.mark.parametrize(("fraction", "lock", "valid"), [
    ("0.25", "true", {"AGY_WEEKLY_MIN_FRAC": "0.25", "AGY_LOCK_ENABLED": "1"}),
    ("0", "0", {"AGY_WEEKLY_MIN_FRAC": "0.0", "AGY_LOCK_ENABLED": "0"}),
    ("1", "yes", {"AGY_WEEKLY_MIN_FRAC": "1.0", "AGY_LOCK_ENABLED": "1"}),
    ("nan", "invalid", {}),
    ("-0.1", "private-value", {}),
    ("1.01", "2", {}),
    ("private-value", "no", {"AGY_LOCK_ENABLED": "0"}),
])
def test_agentctl_fallback_and_systemd_share_guard_env(tmp_path, worker, monkeypatch, capsys, fraction, lock, valid):
    import io

    state, limits = tmp_path / "guard", tmp_path / "settings/limits.json"
    for key, value in {
        "AGY_WEEKLY_MIN_FRAC": fraction, "AGY_LOCK_ENABLED": lock,
        "AGY_EXEC_TIMEOUT": "private-value", "AGY_TOOL_STALL_SEC": "-1",
        "AGY_TASK_STATE": "~/guard", "AGY_TASK_TUNABLES_FILE": "~/settings/limits.json",
        "AGY_TASK_MAX_5H": "0", "AGY_TASK_MAX_DAY": "private-value",
        "AGY_BATCH_PACING_SEC": "0", "AGY_ALLOW_TEST_PACING": "1",
        "AGY_QUOTA_GUARD_DISABLE": "1", "AGY_PRIVATE": "private-value",
        "CODEX_TASK_ALLOW_TEST_PACING": "1", "CODEX_TASK_SKIP_AUTH_CHECK": "1",
        "CODEX_TASK_MAX_5H": "22", "OTHER_ENV": "keep",
    }.items():
        monkeypatch.setenv(key, value)
    ctl = load_script("control-plane/agentctl")
    launches = {}

    def reject_systemd(argv, **kwargs):
        assert argv[0] == "systemd-run"
        launches["unit"] = dict(s.removeprefix("--setenv=").split("=", 1) for s in argv if s.startswith("--setenv="))
        unset = next(s for s in argv if s.startswith("--property=UnsetEnvironment=")).split("=", 2)[2].split()
        assert {"AGY_QUOTA_GUARD_DISABLE", "AGY_ALLOW_TEST_PACING", "CODEX_TASK_ALLOW_TEST_PACING",
                "CODEX_TASK_SKIP_AUTH_CHECK", "AGY_TASK_MAX_DAY", "AGY_BATCH_PACING_SEC",
                "AGY_EXEC_TIMEOUT", "AGY_TOOL_STALL_SEC"}.issubset(unset)
        assert launches["unit"].keys().isdisjoint(unset)
        launches["launcher"] = kwargs["env"]
        return SimpleNamespace(returncode=1)

    def fallback(argv, **kwargs):
        assert "_run" in argv
        launches["popen"] = kwargs["env"]
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(ctl.subprocess, "run", reject_systemd)
    monkeypatch.setattr(ctl.subprocess, "Popen", fallback)
    monkeypatch.setattr(sys, "stdin", io.StringIO("offline"))
    assert ctl.cmd_start([worker.name, "--model", "gemini-test"]) == 0
    assert set(launches) == {"unit", "launcher", "popen"}
    for env in launches.values():
        assert {k: v for k, v in env.items() if k.startswith(("AGY_", "CODEX_TASK_"))} == {
            "AGY_TASK_STATE": str(state), "AGY_TASK_TUNABLES_FILE": str(limits), "AGY_TASK_MAX_5H": "0", **valid,
        }
    assert launches["popen"]["OTHER_ENV"] == "keep"
    assert os.environ["AGY_QUOTA_GUARD_DISABLE"] == os.environ["CODEX_TASK_ALLOW_TEST_PACING"] == "1"
    assert "private-value" not in capsys.readouterr().err


@pytest.mark.parametrize("unit", [True, False])
@pytest.mark.parametrize(("timeout", "stall"), [("31", "7"), ("0", "0")])
def test_agentctl_background_worker_receives_timeouts(tmp_path, worker, monkeypatch, unit, timeout, stall):
    (worker / "tree").mkdir()
    tools = tmp_path / "opt/bin"
    tools.mkdir(parents=True)
    (tools / "python3").symlink_to(sys.executable)
    # Replay just --setenv in a clean service environment, or force the
    # local Popen branch. Both paths run the actual agentctl _run entry.
    systemd = tools / "systemd-run"
    systemd.write_text(
        "#!/usr/bin/env python3\nimport os, sys\n"
        "if os.environ['USE_UNIT'] != '1': sys.exit(1)\n"
        "env = {k: os.environ[k] for k in ('HOME', 'PATH')}\n"
        "env.update(a[9:].split('=', 1) for a in sys.argv if a.startswith('--setenv='))\n"
        "cmd = sys.argv[sys.argv.index('_run') - 3:]\n"
        "os.execve(cmd[0], cmd, env)\n"
    )
    systemd.chmod(0o755)
    binary = tools / "agy"
    binary.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
        "values = [os.getenv(k) for k in ('AGY_EXEC_TIMEOUT', 'AGY_TOOL_STALL_SEC', "
        "'AGY_ALLOW_TEST_PACING', 'AGY_QUOTA_GUARD_DISABLE')]\n"
        "(Path.home()/'received').write_text(json.dumps(values))\n"
        "print('{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"done\"}}')\n"
    )
    binary.chmod(0o755)
    state = Path(os.environ["AGY_TASK_STATE"])
    state.mkdir(mode=0o700, parents=True)
    quota = state / "quota.json"
    quota.write_text(json.dumps({"checked_ts": time.time(), "gemini_weekly_fraction": .8}))
    quota.chmod(0o600)
    for key, value in {
        "PATH": str(tools), "USE_UNIT": str(int(unit)), "AGY_EXEC_TIMEOUT": timeout, "AGY_TOOL_STALL_SEC": stall,
        "AGY_ALLOW_TEST_PACING": "1", "AGY_QUOTA_GUARD_DISABLE": "1",
    }.items():
        monkeypatch.setenv(key, value)
    code, result = agentctl("start", worker.name, "--model", "gemini-test")
    assert code == 0
    job = tmp_path / "jobs" / result["job"]
    deadline = time.monotonic() + 5
    while not (job / "exit").exists() and time.monotonic() < deadline:
        time.sleep(.02)
    assert (job / "unit").exists() is unit
    assert (job / "exit").read_text() == "0", (job / "err.log").read_text()
    assert json.loads((tmp_path / "received").read_bytes()) == [timeout, stall, None, None]


def test_guard_environment_isolation_protects_host_state(tmp_path, monkeypatch):
    host_state = tmp_path / "host"
    for name in ("AGY_TASK_STATE", "AGY_TASK_TUNABLES_FILE", "AGY_TASK_MAX_DAY", "AGY_QUOTA_GUARD_DISABLE",
                 "CODEX_TASK_STATE", "CODEX_TASK_TUNABLES_FILE", "CODEX_TASK_BIN"):
        monkeypatch.setenv(name, str(host_state))
    _isolate_guards(tmp_path, monkeypatch)
    assert {k: v for k, v in os.environ.items() if k.startswith(("AGY_", "CODEX_TASK_"))} == _guard_paths(tmp_path)
    result = subprocess.run([sys.executable, PLANE / "agy-task", "--status", "--cached-only"],
                            check=True, capture_output=True, text=True, timeout=5)
    assert json.loads(result.stdout)["tunables"]["state"] == "default"
    assert (Path(os.environ["AGY_TASK_STATE"]) / ".admit.lock").is_file()
    assert not host_state.exists()


@pytest.mark.parametrize("configured", [False, True])
def test_agentctl_router_session_dirs(tmp_path, configured):
    current = tmp_path / ("custom sessions" if configured else "router/sessions")
    if configured:
        (tmp_path / "xiaor.yaml").write_text("paths:\n  session_dir: custom sessions\n")
    current.mkdir(parents=True)
    legacy = tmp_path / "router/ctx/claude/projects/old"
    legacy.mkdir(parents=True)
    old_turn = json.dumps({"type": "user", "message": {"content": "old"}}) + "\n"
    new_turn = json.dumps({"type": "user", "message": {"content": "new"}}) + "\n"
    for sid in ("old-only", "both"):
        (legacy / f"{sid}.jsonl").write_text(old_turn)
        os.utime(legacy / f"{sid}.jsonl", (1, 1))
    for sid in ("new-only", "both"):
        (current / f"{sid}.jsonl").write_text(new_turn)
    rc, sessions = agentctl("sessions", "router")
    assert rc == 0 and sorted(row["id"] for row in sessions) == ["both", "new-only", "old-only"]
    for sid in ("new-only", "both", "old-only"):
        rc, transcript = agentctl("transcript", "router", sid)
        assert rc == 0
        assert transcript["messages"][0]["blocks"][0]["text"] == ("old" if sid == "old-only" else "new")
    assert agentctl("delsession", "router", "both")[0] == 0
    assert not (current / "both.jsonl").exists() and not (legacy / "both.jsonl").exists()


@pytest.mark.parametrize("field", ["thread_id", "session_id"])
def test_agentctl_jobs_recognize_executor_session(tmp_path, worker, field):
    ctl = load_script("control-plane/agentctl")
    jid = "20261210-123456-abc123"
    job = tmp_path / "jobs" / jid
    job.mkdir(parents=True)
    (job / "meta.json").write_text(json.dumps({"target": worker.name, "args": [worker.name]}))
    event = {"type": "thread.started" if field == "thread_id" else "system", field: "observed-id"}
    (job / "events.jsonl").write_text(json.dumps(event) + "\n")
    assert ctl.job_sid(jid) == "observed-id"
    assert agentctl("tail", jid)[0] == 0
    assert (job / "session_id").read_text() == "observed-id"
    # The first job started a fresh session, so only its emitted SID can reserve it.
    rc, error = agentctl("start", worker.name, "--resume", "observed-id")
    assert rc and "processing this session" in error["error"]
    assert list(job.parent.iterdir()) == [job]


@pytest.mark.parametrize("target,model,explicit", [
    ("demo", "gpt-test", True), ("demo", "gemini-test", False), ("demo", "", False), ("router", "", False)
])
def test_agentctl_rejects_unsupported_fork_before_launch(tmp_path, worker, target, model, explicit):
    (worker / "ctx/codex").mkdir()
    if model and not explicit:
        (worker / "worker.env").write_text(f"export WORKER_MODEL={model}\n")
    if not model and target == worker.name:
        (worker / "ctx/claude").rmdir()
    args = ["--model", model] if explicit else []
    for command in ("start", "send"):
        rc, reply = agentctl(command, target, "--resume", "original", "--fork", *args)
        assert rc and reply["code"] == "FORK_UNSUPPORTED"
    assert not (tmp_path / "jobs").exists()


def test_agentctl_claude_passes_fork_session(tmp_path, worker, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/args"\n')
    fake.chmod(0o755)
    (worker / "tree").mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    proc = subprocess.run(
        [sys.executable, PLANE / "agentctl", "send", worker.name, "--resume", "source", "--fork"],
        check=False, input="branch", capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    args = (tmp_path / "args").read_text().splitlines()
    assert args[args.index("--resume") + 1] == "source" and "--fork-session" in args

    ctl = load_script("control-plane/agentctl")
    jid = "20261210-123456-abcdef"
    job = tmp_path / "jobs" / jid
    job.mkdir(parents=True)
    (job / "meta.json").write_text(json.dumps({"args": [worker.name, "--resume", "source", "--fork"]}))
    assert ctl.job_sid(jid) == "" and ctl.job_resume(jid) == ""
    (job / "events.jsonl").write_text('{"type":"system","session_id":"branch"}\n')
    assert ctl.job_sid(jid) == "branch"


def test_agentctl_managed_skill_is_read_only(tmp_path, worker):
    library = tmp_path / "skill-library"
    library.mkdir()
    md = library / "SKILL.md"
    md.write_text("---\nname: managed\n---\nShared skill\n")
    root = worker / "ctx/claude/skills"
    root.mkdir()
    (root / "managed").symlink_to(library, target_is_directory=True)
    rc, result = agentctl("config", "skill-get", worker.name, "managed")
    assert rc == 0 and result["managed_symlink"] is True and result["text"] == md.read_text()
    for op in ("skill-del", "skill-add", "skill-save"):
        proc = subprocess.run(
            [sys.executable, PLANE / "agentctl", "config", op, worker.name, "managed"],
            check=False, input="---\nname: managed\n---\nEdited", text=True, capture_output=True,
        )
        assert proc.returncode and (root / "managed").is_symlink()
        assert md.read_text() == result["text"]
    original = md.rename(library / "other")
    md.symlink_to(original)
    assert agentctl("config", "skill-get", worker.name, "managed")[0]


def test_patrol_detects_stalled_live_jobs_and_failed_selftasks(router_db, tmp_path, monkeypatch):
    import patrol

    core, c = router_db
    jobs_dir = tmp_path / "jobs"
    stalled = jobs_dir / "20261211-213001-aabbcc"
    stalled.mkdir(parents=True)
    (stalled / "pid").write_text(str(os.getpid()))
    old_ts = time.time() - 3600
    (stalled / "meta.json").write_text(json.dumps({"target": "ml-train", "started": old_ts, "initiator": "cron"}))
    ev = stalled / "events.jsonl"
    ev.write_text('{"event":"step_update"}\n')
    os.utime(ev, (old_ts, old_ts))

    waiting = jobs_dir / "20261211-220001-ddeeff"
    waiting.mkdir(parents=True)
    (waiting / "pid").write_text(str(os.getpid()))
    (waiting / "meta.json").write_text(json.dumps({"target": "hpc-ops", "started": old_ts, "initiator": "cron"}))
    (waiting / "events.jsonl").write_text("")

    with c:
        c.execute(
            "insert into router_timers(due_at,note,kind,status,created_at) values(?,?,?,?,?)",
            (int(time.time()) - 600, "整理健康部署手册", "selftask", "failed", int(time.time()) - 600),
        )

    cfg = {
        "paths": {"jobs_dir": str(jobs_dir), "workers_dir": str(tmp_path / "workers")},
        "patrol": {"checks": {"stalled_job_minutes": 25, "queued_job_wait_minutes": 30}},
    }
    monkeypatch.setattr(patrol, "_state_dir", lambda _cfg: core.STATE)
    found = patrol._find_stalled_live_jobs(cfg)
    reasons = {item["job_id"]: item["reason"] for item in found}
    assert reasons == {
        "20261211-213001-aabbcc": "stalled_in_progress",
        "20261211-220001-ddeeff": "waiting_for_lock",
    }
    failed_st = patrol._find_failed_selftasks(cfg)
    assert len(failed_st) == 1 and failed_st[0]["status"] == "failed"

    # Active lock holder (recently wrote events, even if process started >45m ago) must NOT false-alarm as jammed
    lock_file = tmp_path / "agy.lock"
    lock_file.write_text("")
    active_job = jobs_dir / "20261211-230001-112233"
    active_job.mkdir(parents=True)
    (active_job / "pid").write_text("42424")
    (active_job / "meta.json").write_text(json.dumps({"target": "hpc-ops", "started": old_ts, "initiator": "cron"}))
    (active_job / "events.jsonl").write_text('{"event":"step_update"}\n')
    cfg_lock = {
        "paths": {"jobs_dir": str(jobs_dir), "workers_dir": str(tmp_path / "workers")},
        "patrol": {"checks": {"agy_lock_path": str(lock_file), "agy_lock_stall_minutes": 20, "agy_lock_max_minutes": 45}},
    }
    monkeypatch.setattr(patrol, "_inspect_lock_pids", lambda _p: (42424, [50001, 50002]))
    monkeypatch.setattr(patrol, "_proc_age_minutes", lambda _pid: 60.0)
    monkeypatch.setattr(patrol, "_latest_agy_run_mtime", lambda _pid: 0.0)
    with monkeypatch.context() as mp:
        import fcntl as _fcntl
        mp.setattr(_fcntl, "flock", lambda *a, **kw: (_ for _ in ()).throw(BlockingIOError()))
        assert patrol._check_agy_lock_jam(cfg_lock, []) is None
        os.utime(active_job / "events.jsonl", (old_ts, old_ts))
        jam = patrol._check_agy_lock_jam(cfg_lock, [])
        assert jam is not None and jam["holder_pid"] == 42424 and jam["waiter_count"] == 2


def test_patrol_auto_remediation_runs_and_verifies(router_db, tmp_path, monkeypatch, capsys):
    import patrol

    cfg = {
        "channels": {"wechat_enabled": False},
        "patrol": {
            "enabled": True,
            "auto_remediate": {"enabled": True, "cooldown_minutes": 30},
            "alert_levels": {"auto_heal": "silent", "high": "wechat"},
        },
    }
    state_dir = tmp_path / "router/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(patrol, "_state_dir", lambda _cfg: state_dir)
    monkeypatch.setattr(patrol, "_append_board", lambda *a, **kw: None)
    monkeypatch.setattr(patrol, "_append_history", lambda *a, **kw: None)
    monkeypatch.setattr(patrol.xc, "resolve_identity_file", lambda *a, **kw: tmp_path / "persona.md")
    (tmp_path / "persona.md").write_text("我是小r")

    broken = {
        "live_jobs_count": 1,
        "deadlocks": [],
        "stalled_live_jobs": [{"job_id": "20261211-213001-36a782", "pid": 99999, "target": "ml-train", "reason": "stalled_in_progress", "age_min": 120, "idle_min": 120, "child_cmds": ["clearml_status.py"]}],
        "agy_lock_jam": {"lock_path": "/tmp/.lock", "holder_pid": 99999, "holder_cmd": "agentctl", "holder_job": "20261211-213001-36a782", "holder_age_min": 120, "holder_idle_min": 120, "holder_children": [], "waiter_count": 3, "waiters": []},
        "failed_selftasks": [],
        "stalled_oneshots": [],
        "stale_inbox": [],
        "wechat_fail": None,
        "mem_sync": {"enabled": False, "conflicts": [], "state": "skipped"},
        "disk_alerts": [],
        "service_alerts": [],
        "unread_evolve_alerts": 0,
        "recent_failures": [],
        "online_autodl": [],
        "gpu_idle_alerts": [],
        "heartbeat_stuck": False,
        "high_issues": ["agy_lock_jam:pid=99999:waiters=3:120m", "stalled_job:ml-train:20261211-213001-36a782:stalled_in_progress:120m"],
        "decision_issues": [],
        "info_notes": [],
    }
    clean = {**broken, "stalled_live_jobs": [], "agy_lock_jam": None, "high_issues": []}
    calls = {"n": 0}

    def fake_checks(_cfg):
        calls["n"] += 1
        return broken if calls["n"] == 1 else clean

    rem_calls = []

    def fake_remediate(_cfg, prompt, schema, **_kw):
        rem_calls.append(prompt)
        return {
            "resolved": True,
            "root_cause": "ml-train 阻塞在 clearml_status.py 占住 agy 锁",
            "actions_taken": ["agentctl cancel 20261211-213001-36a782", "清理 3_analyze.lock"],
            "notify_owner": False,
            "urgent": False,
            "wechat_text": "",
            "board_line": "已自动取消卡死任务并释放 agy 锁",
        }

    monkeypatch.setattr(patrol, "_run_zero_token_checks", fake_checks)
    monkeypatch.setattr(patrol, "_call_agy_remediate", fake_remediate)
    rc = patrol.run_patrol(cfg, force=True, as_json=True)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tier"] == "auto_remediated" and out["resolved"] is True
    assert len(rem_calls) == 1 and "clearml_status.py" in rem_calls[0]
    assert calls["n"] == 2  # pre-check + post-heal verification


def test_selftask_does_not_fallback_to_toolless_claude_and_hop2_keeps_draft(router_db, tmp_path, monkeypatch):
    core, c = router_db
    (core.ROOT / "workers").mkdir(parents=True, exist_ok=True)
    called_claude = []
    with monkeypatch.context() as mp:
        mp.setattr(
            core.alwayson, "chat_with_gemini",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("gemini chat hop0 busy: 全局 agy 锁等待超过 900s")),
        )
        mp.setattr("session_history.model_request", lambda *a, **kw: called_claude.append(True))
        with pytest.raises(RuntimeError, match="全局 agy 锁等待超过 900s"):
            core.ask(c, "self-11", "执行后台任务", "wechat", long=True)
    assert not called_claude

    # Verify hop2 prompt retains hop1 draft reply when an action returns ok=False
    seen_prompts = []

    def fake_run(cmd, input=None, **kw):
        seen_prompts.append(input or "")
        if len(seen_prompts) == 1:
            data = {
                "mode": "act",
                "reply": "查到 T11 因锁超时切备用线路失败，我已现场补写部署手册。",
                "actions": [{"tool": "propose_evolve", "args_json": json.dumps({"title": "t", "source": "s", "expected": "e", "modules": ["router/protected/policy.json"], "acceptance": "a"})}],
                "need_followup": False,
            }
        else:
            data = {"mode": "reply", "reply": "如实说明 T11 失败且提案路径被拒。", "actions": [], "need_followup": False}
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": data, "model": "gemini-test", "usage": {}}), returncode=0)

    monkeypatch.setattr(core.alwayson.subprocess, "run", fake_run)
    monkeypatch.setattr(core.alwayson, "_compact_context_pack", lambda *a: "ctx")
    monkeypatch.setattr(core.alwayson, "_workspace_auto_commit", lambda *a: None)
    out = core.alwayson.chat_with_gemini(
        c, "wechat-owner", "怎么没动静了", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "怎么没动静了"}],
        available_tools=[{"name": "propose_evolve", "description": "d", "input_schema": {"properties": {}, "required": []}}],
        tool_fn=lambda *a: {"ok": False, "error": "涉及模块含 protected 或不允许的模块路径"},
        workers_list=[],
    )
    assert "如实说明" in out and len(seen_prompts) == 2
    assert "查到 T11 因锁超时切备用线路失败" in seen_prompts[1]


def test_patrol_collect_usage_recognizes_gemini_opencode_and_cancelled(tmp_path, monkeypatch):
    import patrol
    import xiaor_config as xc

    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setattr(xc, "xiaor_home", lambda cfg=None: tmp_path)
    jobs = tmp_path / "jobs"
    now = time.time()

    # 1) Gemini agy job with SUCCESS result -> must NOT count as failure
    j1 = jobs / "20261212-100001-agyok"
    j1.mkdir(parents=True)
    (j1 / "meta.json").write_text(json.dumps({"target": "ml-train", "started": now - 60, "args": ["ml-train", "--model", "gemini-4-neon-high"]}))
    (j1 / "events.jsonl").write_text(
        json.dumps({"event": "step_update", "step_update": {"step_index": 1}}) + "\n"
        + json.dumps({"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 1200, "output_tokens": 300}}}) + "\n"
    )
    (j1 / "exit").write_text("0\n")

    # 2) Gemini agy job with default model (weclaw) and exit=0 -> must NOT count as failure
    j2 = jobs / "20261212-100002-agydef"
    j2.mkdir(parents=True)
    (j2 / "meta.json").write_text(json.dumps({"target": "hpc-ops", "started": now - 50, "args": ["hpc-ops", "--initiator", "weclaw"]}))
    (j2 / "events.jsonl").write_text(json.dumps({"event": "step_update", "step_update": {"step_index": 1}}) + "\n")
    (j2 / "exit").write_text("0\n")

    # 3) Explicitly cancelled job -> skipped from failure count
    j3 = jobs / "20261212-100003-cancel"
    j3.mkdir(parents=True)
    (j3 / "meta.json").write_text(json.dumps({"target": "ml-train", "started": now - 40, "args": ["ml-train", "--model", "gemini-4-neon-high"]}))
    (j3 / "cancelled").write_text("1\n")

    # 4) Two genuine Claude exit=1 failures -> MUST still be reported
    for idx in (4, 5):
        jf = jobs / f"20261212-10000{idx}-claudefail"
        jf.mkdir(parents=True)
        (jf / "meta.json").write_text(json.dumps({"target": "ml-train", "started": now - 30 + idx, "args": ["ml-train", "--initiator", "cron", "--model", "claude-opus-5-5"]}))
        (jf / "events.jsonl").write_text("")
        (jf / "exit").write_text("1\n")

    usage = patrol.collect_usage({"paths": {"jobs_dir": str(jobs)}}, hours=24)
    assert usage["agentctl_runs"] == 5
    assert len(usage["consecutive_failures"]) == 1
    assert "claude-opus-5-5" in usage["consecutive_failures"][0]
    assert "失败 2 次" in usage["consecutive_failures"][0]
    assert "gemini-4-neon-high" not in " ".join(usage["consecutive_failures"])


def test_mac_codex_offline_and_protected_write_guard(monkeypatch, capsys):
    mc = load_script("control-plane/mac-codex")
    monkeypatch.setattr(mc, "check_online", lambda: (False, "Connection refused"))
    rc = mc.main(["status"])
    assert rc == 75
    assert "offline" in capsys.readouterr().err

    monkeypatch.setattr(mc, "check_online", lambda: (True, ""))
    rc2 = mc.main(["write", "-C", "/Users/demo/Documents/Obsidian Vault/notes", "--prompt", "hi"])
    assert rc2 == 2
    assert "Obsidian Vault" in capsys.readouterr().err


def test_agy_task_selftask_lane_isolated_from_batch_lock(tmp_path, monkeypatch, capsys):
    import fcntl

    agy = load_script("control-plane/agy-task")
    state = tmp_path / "agy-state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr(agy, "STATE", str(state))
    monkeypatch.setattr(agy, "LOCK_FILE", str(state / ".lock"))
    monkeypatch.setattr(agy, "LOCK_FILE_INTERACTIVE", str(state / ".lock-interactive"))
    monkeypatch.setattr(agy, "LOCK_FILE_SELFTASK", str(state / ".lock-selftask"))
    monkeypatch.setattr(agy, "LOCK_FILE_XIAOR_BG", str(state / ".lock-xiaor-bg"))
    monkeypatch.setattr(agy, "USAGE_LOG", str(state / "usage.jsonl"))
    monkeypatch.setattr(agy, "COOLDOWN_FILE", str(state / "cooldown.json"))
    monkeypatch.setattr(agy, "QUOTA_FILE", str(state / "quota.json"))
    monkeypatch.setattr(agy, "OPENCODE_COOLDOWN_FILE", str(state / "opencode-cooldown.json"))
    monkeypatch.setattr(agy, "OPENCODE_BIN", str(tmp_path / "no-opencode"))
    monkeypatch.setattr(agy, "RUNS_DIR", str(state / "runs"))
    monkeypatch.setattr(agy, "LAST_BATCH_TS", str(state / ".last-batch-ts"))
    monkeypatch.setenv("AGY_QUOTA_GUARD_DISABLE", "1")

    # Hold batch .lock exclusively to simulate a legacy lock holder.
    with (state / ".lock").open("w") as batch_lk:
        os.fchmod(batch_lk.fileno(), 0o600)
        fcntl.flock(batch_lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (tmp_path / "p.txt").write_text("hello", encoding="utf-8")
        (state / "cooldown.json").write_text(
            json.dumps({"until": time.time() + 60, "until_str": "2099-01-01 00:00:00", "reason": "test"}),
            encoding="utf-8",
        )
        (state / "cooldown.json").chmod(0o600)
        # 0) Default lockless concurrent mode: batch must NOT block on .lock (proceeds straight to cooldown)
        monkeypatch.delenv("AGY_TASK_LOCK_ENABLED", raising=False)
        monkeypatch.setattr(
            sys,
            "argv",
            ["agy-task", "--lane", "batch", "--lock-wait", "1", "--prompt-file", str(tmp_path / "p.txt")],
        )
        rc0 = agy.main()
        out0 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rc0 == 1 and out0["status"] == "cooldown"

        # 1) Opt-in serial lock mode (AGY_TASK_LOCK_ENABLED=1): batch caller with --lock-wait 1 must hit busy
        monkeypatch.setenv("AGY_TASK_LOCK_ENABLED", "1")
        monkeypatch.setattr(
            sys,
            "argv",
            ["agy-task", "--lane", "batch", "--lock-wait", "1", "--prompt-file", str(tmp_path / "p.txt")],
        )
        rc = agy.main()
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rc == 1 and out["status"] == "busy" and "batch" in out["error"]

        # 2) selftask caller must NOT block on batch .lock (it proceeds to cooldown check cleanly)
        monkeypatch.setattr(
            sys,
            "argv",
            ["agy-task", "--lane", "selftask", "--lock-wait", "1", "--prompt-file", str(tmp_path / "p.txt")],
        )
        rc2 = agy.main()
        out2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rc2 == 1 and out2["status"] == "cooldown"

        # 2b) xiaor-bg caller must ALSO NOT block on batch .lock
        monkeypatch.setattr(
            sys,
            "argv",
            ["agy-task", "--lane", "xiaor-bg", "--lock-wait", "1", "--prompt-file", str(tmp_path / "p.txt")],
        )
        rc3 = agy.main()
        out3 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rc3 == 1 and out3["status"] == "cooldown"

        # 3) --status separates batch / interactive / selftask / xiaor-bg lanes
        now = time.time()
        (state / "usage.jsonl").write_text(
            "\n".join(
                json.dumps(r)
                for r in [
                    {"ts": now, "name": "ml", "lane": "batch", "status": "ok"},
                    {"ts": now, "name": "chat", "lane": "interactive", "status": "ok"},
                    {"ts": now, "name": "st1", "lane": "selftask", "status": "ok"},
                    {"ts": now, "name": "st2", "lane": "selftask", "status": "ok"},
                    {"ts": now, "name": "dream", "lane": "xiaor-bg", "status": "ok"},
                    {"ts": now, "name": "flush", "lane": "xiaor-bg", "status": "ok"},
                    {"ts": now, "name": "brief", "lane": "xiaor-bg", "status": "ok"},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (state / "usage.jsonl").chmod(0o600)
        monkeypatch.setattr(sys, "argv", ["agy-task", "--status"])
        assert agy.main() == 0
        st = json.loads(capsys.readouterr().out)
        assert st["last_5h"] == 1 and st["interactive_5h"] == 1 and st["selftask_5h"] == 2 and st["xiaor_bg_5h"] == 3
        assert "quota" in st and "opencode" in st and st["opencode"]["runs_24h"] == 0


def test_agentctl_excludes_selftask_from_batch_quota(tmp_path, monkeypatch):
    ctl = load_script("control-plane/agentctl")
    usage = tmp_path / "usage.jsonl"
    now = time.time()
    usage.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"ts": now - 10, "lane": "selftask", "status": "error"},
                {"ts": now - 9, "lane": "xiaor-bg", "status": "error"},
                {"ts": now - 8, "lane": "selftask", "status": "error"},
                {"ts": now - 7, "lane": "xiaor-bg", "status": "error"},
                {"ts": now - 7, "lane": "interactive", "status": "ok"},
                {"ts": now - 6, "lane": "batch", "status": "ok"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    usage.chmod(0o600)
    monkeypatch.setattr(ctl, "AGY_USAGE", str(usage))
    monkeypatch.setattr(ctl, "AGY_COOLDOWN", str(tmp_path / "cooldown.json"))
    assert ctl._agy_usage_counts() == (1, 1)
    assert ctl._agy_recent_consec_errors() == 0


def test_selfrun_defers_on_hop0_busy_then_fails_with_callname(router_db, tmp_path, monkeypatch):
    core, c = router_db
    persona = tmp_path / "persona.md"
    persona.write_text("- 称呼他“老大”（测试人设）。\n", encoding="utf-8")
    monkeypatch.setattr(core, "PERSONA", persona)
    monkeypatch.setattr(core, "SELFRUN_MAX_RETRIES", 2)

    pushed = []
    monkeypatch.setattr(core.alwayson, "queue_or_push", lambda conn, text, urgent=False: pushed.append((text, urgent)))
    failures = []
    monkeypatch.setattr(core.evolve_client, "record_failure", lambda *args, **kwargs: failures.append(args))

    with c:
        c.execute(
            "insert into router_timers(id,due_at,note,kind,status,created_at) values(16,100,'交付测试','selftask','running',100)"
        )

    # 1) hop0 busy -> deferred cleanly (open, due_at bumped, no push, no failure)
    monkeypatch.setattr(
        core,
        "ask",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("gemini chat hop0 busy: agy 锁(selftask)等待超过 1800s")),
    )
    assert core.run_selfrun(c, 16) == "deferred"
    row = c.execute("select status, due_at from router_timers where id=16").fetchone()
    assert row["status"] == "open" and row["due_at"] > 100
    assert core.setting(c, "selfrun-retry:16") == "1"
    assert not pushed and not failures

    # 2) second transient busy -> still deferred
    assert core.run_selfrun(c, 16) == "deferred"
    assert core.setting(c, "selfrun-retry:16") == "2"
    assert not pushed and not failures

    # 3) third transient busy exceeds max retries -> failed, notifies with persona callname "老大", records failure
    assert core.run_selfrun(c, 16) == "failed"
    assert c.execute("select status from router_timers where id=16").fetchone()["status"] == "failed"
    assert core.setting(c, "selfrun-retry:16") == ""
    assert len(pushed) == 1 and pushed[0][0].startswith("老大，后台任务 T16 没做完：")
    assert len(failures) == 1

    # 4) non-hop0 failure must NOT defer (fails immediately to avoid duplicate side effects)
    with c:
        c.execute(
            "insert into router_timers(id,due_at,note,kind,status,created_at) values(17,100,'中途失败','selftask','running',100)"
        )
    monkeypatch.setattr(
        core,
        "ask",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("gemini chat hop1 error: boom")),
    )
    assert core.run_selfrun(c, 17) == "failed"
    assert c.execute("select status from router_timers where id=17").fetchone()["status"] == "failed"


def test_chat_with_gemini_long_uses_selftask_lane(router_db, monkeypatch):
    core, c = router_db
    seen_cmd = []

    def fake_run(cmd, **kwargs):
        seen_cmd.append(cmd)
        payload = {"ok": True, "model": "gemini-4-neon-medium", "data": {"mode": "reply", "reply": "搞定", "actions": [], "need_followup": False}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(core.alwayson.subprocess, "run", fake_run)
    monkeypatch.setattr(core.alwayson, "_compact_context_pack", lambda *args, **kwargs: "")
    reply = core.alwayson.chat_with_gemini(
        c,
        "self-16",
        "跑后台任务",
        "wechat",
        sysmsg="sys",
        messages=[{"role": "user", "content": "跑后台任务"}],
        available_tools=[],
        tool_fn=lambda *a, **kw: "",
        workers_list=[],
        long=True,
    )
    assert reply == "搞定"
    assert seen_cmd and "--lane" in seen_cmd[0]
    assert seen_cmd[0][seen_cmd[0].index("--lane") + 1] == "selftask"
    assert seen_cmd[0][seen_cmd[0].index("--lock-wait") + 1] == "1800"


def test_selfrun_requires_pre_execution_refusal_and_owner_feedback(router_db):
    core, _ = router_db
    assert core._is_transient_selfrun_error(RuntimeError("gemini chat hop0 preflight cooldown: wait"))
    assert not core._is_transient_selfrun_error(RuntimeError("gemini chat hop0 cooldown: model quota"))
    assert not core._is_transient_selfrun_error(RuntimeError("gemini chat hop1 preflight busy: wait"))
    assert not core.MEMORY_FEEDBACK_RE.search("我忘记了密码")
    assert core.MEMORY_FEEDBACK_RE.search("你又忘记了昨天的约定")


@pytest.mark.parametrize("mode", ["added", "resumed", "symlink"])
def test_mac_codex_checks_effective_write_roots(tmp_path, monkeypatch, mode):
    import io
    import runpy

    mc = load_script("control-plane/mac-codex")
    secret = tmp_path / ".ssh"
    secret.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(secret)
    work = tmp_path / "project"
    work.mkdir()
    meta = tmp_path / "run"
    meta.mkdir()
    (meta / "meta.json").write_text(json.dumps({"cwd": str(link), "sandbox": "workspace-write"}))
    args = SimpleNamespace(subcommand="resume" if mode == "resumed" else "write",
                           from_run=str(meta) if mode == "resumed" else None,
                           cwd={"resumed": None, "added": str(work), "symlink": str(link)}[mode],
                           add_dir=[str(link)] if mode == "added" else [], codex_bin=None, out_dir=None,
                           sandbox=None, func=lambda _: pytest.fail("protected delegate ran"))
    monkeypatch.setattr(runpy, "run_path", lambda _: {"build_parser": lambda: SimpleNamespace(parse_args=lambda _: args)})
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    monkeypatch.setattr(sys, "argv", ["remote", "delegate"])
    with pytest.raises(SystemExit, match="受保护"):
        mc.remote_main()


def test_agentctl_drains_worker_inbox_on_new_session_only(tmp_path, monkeypatch):
    ctl = load_script("control-plane/agentctl")
    monkeypatch.setattr(ctl, "AGENTS", str(tmp_path))
    inbox = tmp_path / "workers" / "ml-train" / "mailbox" / "inbox"
    inbox.mkdir(parents=True)
    msg = inbox / "1797000001.user-mac.msg"
    msg.write_text("user-mac\t2026-12-13T12:00:00+08:00\t请补入 abl5_nobridge\n", encoding="utf-8")

    # 1) 续聊与 5_verify 盲审不得消费信箱
    assert ctl._drain_worker_inbox("ml-train", "继续跑", want="sid-1") == "继续跑"
    assert ctl._drain_worker_inbox("ml-train", "请阅读 roles/5_verify.md 进行独立复核", want="") == "请阅读 roles/5_verify.md 进行独立复核"
    assert msg.is_file()

    # 2) 正常新会话自动读取并原子移入 read/
    merged = ctl._drain_worker_inbox("ml-train", "先读 roles/3_analyze.md", want="")
    assert "请补入 abl5_nobridge" in merged
    assert merged.endswith("先读 roles/3_analyze.md")
    assert not msg.exists()
    assert (tmp_path / "workers" / "ml-train" / "mailbox" / "read" / "read-1797000001.user-mac.msg").is_file()


def _write_pending_wechat(queue_dir, name, text, *, received=None, msg_id=None):
    pending = queue_dir / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    payload = {"id": msg_id or name, "text": text}
    if received is not None:
        payload["received"] = received
    (pending / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_wechat_coalesce_text_then_image_debounce(router_db, tmp_path, monkeypatch):
    """复现 23:06 场景：先发文字「这个是什么」，3.2s 后补发图片，应滑窗合并为同一轮只回一次。"""
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {
            "channels": {
                "wechat_coalesce": True,
                "wechat_debounce_seconds": 6.0,
                "wechat_media_debounce_seconds": 15.0,
                "wechat_debounce_max_wait_seconds": 35.0,
                "wechat_debounce_poll_seconds": 0.25,
            }
        },
    )

    clock = [1000.2]
    img_text = "[微信收到图片] 大小：221.5 KB｜已保存路径：/data/agents/upload/1797260796-wechat-image.jpg"
    _write_pending_wechat(queue, "0001", "这个是什么", received=1000.0)
    injected = [False]

    def fake_sleep(dt):
        clock[0] += dt
        if not injected[0] and clock[0] >= 1003.2:
            injected[0] = True
            _write_pending_wechat(queue, "0002", img_text, received=1003.2)

    files, items, waited = core._collect_wechat_batch(c, now_fn=lambda: clock[0], sleep_fn=fake_sleep)
    assert [f.stem for f in files] == ["0001", "0002"]
    assert [it["text"] for it in items] == ["这个是什么", img_text]
    assert abs(clock[0] - 1009.2) < 1e-6
    assert abs(waited - 9.0) < 1e-6

    # 端到端通过 run_wechat_queue 校验：仅调一次 handle、仅推一次微信、日志含 merged=2
    _write_pending_wechat(queue, "0001", "这个是什么", received=1000.0)
    _write_pending_wechat(queue, "0002", img_text, received=1003.2)
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    handled = []
    sent = []
    logs = []
    monkeypatch.setattr(core, "wechat_log", lambda ev, **kw: logs.append((ev, kw)))
    monkeypatch.setattr(core, "handle", lambda conn, sid, text, origin: (handled.append((text, core._WECHAT_BATCH_PARTS.get())), "已看图回答")[1])
    monkeypatch.setattr(core.alwayson, "_push_wechat", sent.append)
    core.run_wechat_queue(c)
    assert len(handled) == 1
    assert handled[0][0] == f"这个是什么\n\n{img_text}"
    assert handled[0][1] == ["这个是什么", img_text]
    assert sent == ["已看图回答"]
    assert any(ev == "start" and kw.get("merged") == 2 for ev, kw in logs)
    assert any(ev == "done" and kw.get("merged") == 2 for ev, kw in logs)


def test_wechat_coalesce_bare_image_waits_longer_then_merges_text(router_db, tmp_path, monkeypatch):
    """复现 10:28 场景：先发裸图，11s 后打字提问，裸图应走 15s 长防抖并在收到文字后切回 6s 合并。"""
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {
            "channels": {
                "wechat_coalesce": True,
                "wechat_debounce_seconds": 6.0,
                "wechat_media_debounce_seconds": 15.0,
                "wechat_debounce_max_wait_seconds": 35.0,
                "wechat_debounce_poll_seconds": 0.5,
            }
        },
    )

    clock = [2000.2]
    img_text = "[微信收到图片] 大小：222.7 KB｜已保存路径：/data/agents/upload/a.jpg"
    q_text = "介绍一下这些 我才开始玩币不太懂"
    _write_pending_wechat(queue, "0001", img_text, received=2000.0)
    injected = [False]

    def fake_sleep(dt):
        clock[0] += dt
        if not injected[0] and clock[0] >= 2011.0:
            injected[0] = True
            _write_pending_wechat(queue, "0002", q_text, received=2011.0)

    files, items, _ = core._collect_wechat_batch(c, now_fn=lambda: clock[0], sleep_fn=fake_sleep)
    assert [f.stem for f in files] == ["0001", "0002"]
    assert [it["text"] for it in items] == [img_text, q_text]
    assert abs(clock[0] - 2017.0) < 1e-6


def test_wechat_coalesce_bare_media_alone_and_voice_distinction(router_db, tmp_path, monkeypatch):
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {
            "channels": {
                "wechat_coalesce": True,
                "wechat_debounce_seconds": 6.0,
                "wechat_media_debounce_seconds": 15.0,
                "wechat_debounce_max_wait_seconds": 35.0,
                "wechat_debounce_poll_seconds": 0.5,
            }
        },
    )

    assert core._is_bare_wechat_media("[微信收到图片] 大小：10 KB｜已保存路径：/tmp/a.jpg")
    assert core._is_bare_wechat_media("[微信收到文件] 文件名：a.pdf｜大小：1 MB｜已保存路径：/tmp/a.pdf")
    assert core._is_bare_wechat_media("[微信收到语音] 大小：12 KB｜已保存路径：/tmp/v.silk")
    assert not core._is_bare_wechat_media("[微信收到语音] 语音转文字：查一下超算｜大小：12 KB｜已保存路径：/tmp/v.silk")

    # 裸图无后续 -> 15s 自动放行
    clock = [3000.0]
    _write_pending_wechat(queue, "0001", "[微信收到图片] 大小：10 KB｜已保存路径：/tmp/a.jpg", received=3000.0)
    files, _, _ = core._collect_wechat_batch(c, now_fn=lambda: clock[0], sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt))
    assert [f.stem for f in files] == ["0001"]
    assert abs(clock[0] - 3015.0) < 1e-6
    (queue / "pending" / "0001.json").unlink()

    # 有转写语音 -> 走 6s 常规防抖而非 15s
    clock = [4000.0]
    _write_pending_wechat(queue, "0002", "[微信收到语音] 语音转文字：查一下超算｜大小：12 KB", received=4000.0)
    files, _, _ = core._collect_wechat_batch(c, now_fn=lambda: clock[0], sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt))
    assert [f.stem for f in files] == ["0002"]
    assert abs(clock[0] - 4006.0) < 1e-6


def test_wechat_coalesce_max_wait_cap(router_db, tmp_path, monkeypatch):
    """持续连发气泡不得无限拖延，到达 max_wait 上限必须落袋。"""
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {
            "channels": {
                "wechat_coalesce": True,
                "wechat_debounce_seconds": 6.0,
                "wechat_media_debounce_seconds": 15.0,
                "wechat_debounce_max_wait_seconds": 20.0,
                "wechat_debounce_poll_seconds": 0.5,
            }
        },
    )

    clock = [5000.0]
    next_idx = [2]
    next_emit = [5003.0]
    _write_pending_wechat(queue, "0001", "第1句", received=5000.0)

    def fake_sleep(dt):
        clock[0] += dt
        if clock[0] >= next_emit[0]:
            _write_pending_wechat(queue, f"{next_idx[0]:04d}", f"第{next_idx[0]}句", received=clock[0])
            next_idx[0] += 1
            next_emit[0] = clock[0] + 3.0

    files, _, waited = core._collect_wechat_batch(c, now_fn=lambda: clock[0], sleep_fn=fake_sleep)
    assert len(files) >= 5
    assert abs(clock[0] - 5020.0) < 1e-6
    assert abs(waited - 20.0) < 1e-6


def test_wechat_coalesce_control_commands_and_xiao3_boundaries(router_db, tmp_path, monkeypatch):
    """控制命令零等待且绝不合并；小3单次直呼可与后续图片合并，但不会误吞入前序小r消息。"""
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {
            "channels": {
                "wechat_coalesce": True,
                "wechat_debounce_seconds": 6.0,
                "wechat_media_debounce_seconds": 15.0,
                "wechat_debounce_max_wait_seconds": 35.0,
                "wechat_debounce_poll_seconds": 0.25,
            }
        },
    )

    # 1) 队首控制命令：0 等待、不合并后续消息
    slept = []
    _write_pending_wechat(queue, "0001", "/ping", received=6000.0)
    _write_pending_wechat(queue, "0002", "顺便问个事", received=6000.1)
    files, _, waited = core._collect_wechat_batch(c, now_fn=lambda: 6000.2, sleep_fn=slept.append)
    assert [f.stem for f in files] == ["0001"]
    assert waited == 0.0 and slept == []
    for f in (queue / "pending").glob("*.json"):
        f.unlink()

    # 2) 普通消息后跟控制命令：碰到边界立即落袋普通消息，再单独执行控制命令
    _write_pending_wechat(queue, "0001", "查一下超算", received=6100.0)
    _write_pending_wechat(queue, "0002", "提醒 +2h 看结果", received=6101.0)
    _write_pending_wechat(queue, "0003", "再看下 4080", received=6101.5)
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    seen = []
    monkeypatch.setattr(core, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setattr(core, "handle", lambda conn, sid, text, origin: (seen.append(text), f"ok:{text}")[1])
    monkeypatch.setattr(core.alwayson, "_push_wechat", lambda _t: None)
    core.run_wechat_queue(c)
    assert seen == ["查一下超算", "提醒 +2h 看结果", "再看下 4080"]

    # 3) 「小3：问题」+「图片」合并；「普通问题」+「小3：问题」断开不混
    seen.clear()
    _write_pending_wechat(queue, "0001", "帮我看下 4080")
    _write_pending_wechat(queue, "0002", "小3：这张图啥意思")
    _write_pending_wechat(queue, "0003", "[微信收到图片] 大小：10 KB｜已保存路径：/tmp/x.jpg")
    _write_pending_wechat(queue, "0004", "/小3 状态")
    core.run_wechat_queue(c)
    assert seen == [
        "帮我看下 4080",
        "小3：这张图啥意思\n\n[微信收到图片] 大小：10 KB｜已保存路径：/tmp/x.jpg",
        "/小3 状态",
    ]

    # 4) 持久小3模式下：「状态」是控制命令，「普通文字+图片」仍正常合并
    seen.clear()
    core.save(c, "wechat-target", "xiao3")
    _write_pending_wechat(queue, "0001", "状态")
    _write_pending_wechat(queue, "0002", "解释一下")
    _write_pending_wechat(queue, "0003", "[微信收到图片] 大小：10 KB｜已保存路径：/tmp/y.jpg")
    core.run_wechat_queue(c)
    assert seen == [
        "状态",
        "解释一下\n\n[微信收到图片] 大小：10 KB｜已保存路径：/tmp/y.jpg",
    ]


def test_wechat_coalesce_disabled_and_crash_recovery(router_db, tmp_path, monkeypatch):
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core, "wechat_log", lambda *a, **kw: None)
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)

    # 1) wechat_coalesce=False 时退回逐条处理且零等待
    monkeypatch.setattr(core.xc, "load_config", lambda *a, **kw: {"channels": {"wechat_coalesce": False}})
    _write_pending_wechat(queue, "0001", "第一句", received=time.time())
    _write_pending_wechat(queue, "0002", "第二句", received=time.time())
    seen = []
    monkeypatch.setattr(core, "handle", lambda conn, sid, text, origin: (seen.append(text), "ok")[1])
    monkeypatch.setattr(core.alwayson, "_push_wechat", lambda _t: None)
    core.run_wechat_queue(c)
    assert seen == ["第一句", "第二句"]

    # 2) 崩溃恢复：processing 已有合并批次，但 pending 源文件尚未删完时应自动去重，不重复执行
    monkeypatch.setattr(core.xc, "load_config", lambda *a, **kw: {"channels": {"wechat_coalesce": True}})
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    (queue / "processing").mkdir(parents=True, exist_ok=True)
    _write_pending_wechat(queue, "0010", "第一句")
    _write_pending_wechat(queue, "0011", "第二句")
    (queue / "processing" / "0010.json").write_text(
        json.dumps(
            {
                "id": "0010",
                "merged_ids": ["0010", "0011"],
                "merged_files": ["0010.json", "0011.json"],
                "merged_count": 2,
                "raw_texts": ["第一句", "第二句"],
                "text": "第一句\n\n第二句",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    seen.clear()
    pushed = []
    monkeypatch.setattr(core.alwayson, "_push_wechat", pushed.append)
    core.run_wechat_queue(c)
    assert seen == []
    assert len(pushed) == 1 and "连发的 2 条消息" in pushed[0]
    assert not (queue / "pending" / "0010.json").exists()
    assert not (queue / "pending" / "0011.json").exists()
    assert (queue / "done" / "0010.json").exists()


def test_wechat_strip_current_turns_dedupes_merged_batch(router_db):
    core, _ = router_db
    img = "[微信收到图片] 大小：221.5 KB｜已保存路径：/data/agents/upload/x.jpg"
    history = [
        {"role": "user", "content": "之前的老问题"},
        {"role": "assistant", "content": "之前的回复"},
        {"role": "user", "content": "这个是什么"},
        {"role": "user", "content": img},
    ]
    core._strip_current_wechat_turns(history, f"这个是什么\n\n{img}", ["这个是什么", img])
    assert history == [
        {"role": "user", "content": "之前的老问题"},
        {"role": "assistant", "content": "之前的回复"},
    ]

    # 即使最后一条尚未落盘到 weclaw 日志，也能准确去重前一条而不误删历史
    history2 = [
        {"role": "user", "content": "这个是什么"},
        {"role": "assistant", "content": "上一轮回答"},
        {"role": "user", "content": "这个是什么"},
    ]
    core._strip_current_wechat_turns(history2, f"这个是什么\n\n{img}", ["这个是什么", img])
    assert history2 == [
        {"role": "user", "content": "这个是什么"},
        {"role": "assistant", "content": "上一轮回答"},
    ]


def test_wechat_default_debounce_and_interject_defaults(router_db, monkeypatch):
    core, _ = router_db
    monkeypatch.delenv("ROUTER_WECHAT_NO_DEBOUNCE", raising=False)
    monkeypatch.setattr(core.xc, "load_config", lambda *a, **kw: {"channels": {}})
    cfg = core.wechat_coalesce_config()
    assert cfg["enabled"] is True
    assert cfg["debounce"] == 8.0
    assert cfg["media_debounce"] == 15.0
    assert cfg["max_wait"] == 40.0
    assert cfg["interject_enabled"] is True
    assert cfg["interject_debounce"] == 4.0
    assert cfg["interject_max_rounds"] == 3


def _run_with_tool_interrupt(cmd, *, signal_file, env, **kwargs):
    ready = signal_file.with_suffix(".ready")

    def _trigger():
        deadline = time.monotonic() + 5
        while not ready.exists():
            if time.monotonic() >= deadline:
                pytest.fail(f"Timed out waiting for first tool event at {ready}")
            time.sleep(0.01)
        time.sleep(0.05)  # Give agy-task time to consume the flushed tool event.
        sent_at = time.monotonic()
        signal_file.write_text("changed", encoding="utf-8")
        return sent_at

    with ThreadPoolExecutor(max_workers=1) as pool:
        trigger = pool.submit(_trigger)
        proc = subprocess.run(cmd, env={**env, "FAKE_TOOL_READY": str(ready)}, **kwargs)
        finished_at = time.monotonic()
        sent_at = trigger.result()
        assert sent_at < finished_at, "agy-task exited before the interrupt was sent"
        return proc, finished_at - sent_at


def test_agy_task_interrupt_readonly_preempt_vs_side_effect_guard_and_force(tmp_path):
    """验证 agy-task 三条安全契约：
    1) 纯思考/只读 read_file 阶段收到 --interrupt-file 信号立即安全中止（status=interrupted）；
    2) 一旦调用 run_command，普通 --interrupt-file 绝不强杀半截命令（正常完成 status=ok）；
    3) 收到 --force-interrupt-file（/打断）即使在 run_command 中也立即中止（status=force_interrupted, had_side_effect_tool=True）。
    """
    home = tmp_path / "home"
    opt_bin = home / "opt" / "bin"
    opt_bin.mkdir(parents=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "agy-plan-settings.json").write_text("{}\n", encoding="utf-8")

    fake_agy = opt_bin / "agy"
    fake_agy.write_text(
        """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
if len(sys.argv) > 1 and sys.argv[1] == "usage":
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [{"id": "gemini-weekly", "remaining_fraction": 0.8, "reset_time": "2099-01-01T00:00:00Z"}, {"id": "gemini-5h", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"}]}]}}}), flush=True)
    sys.exit(0)
mode = os.environ.get("FAKE_AGY_MODE", "readonly")
ready = Path(os.environ["FAKE_TOOL_READY"])
if mode == "readonly":
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "read_file", "tool_info": {"name": "read_file"}}}), flush=True)
    ready.touch()
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file"}}), flush=True)
    time.sleep(10)
elif mode == "run_cmd_finish":
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"name": "run_command"}}}), flush=True)
    ready.touch()
    time.sleep(1.2)
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "run_command"}}), flush=True)
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "done", "usage": {}}}), flush=True)
elif mode == "run_cmd_hang":
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"name": "run_command"}}}), flush=True)
    ready.touch()
    time.sleep(10)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    agy_task = PLANE / "agy-task"
    base_env = {**os.environ, **_guard_paths(home), "HOME": str(home), "AGENTS": str(agents), "XIAOR_HOME": str(agents)}

    def _run_case(mode, use_force=False):
        sig = tmp_path / f"sig-{mode}"
        sig.write_text("base", encoding="utf-8")
        force = tmp_path / f"force-{mode}"
        force.write_text("fbase", encoding="utf-8")
        p, elapsed = _run_with_tool_interrupt(
            [
                sys.executable, str(agy_task),
                "--name", f"test-{mode}", "--lane", "interactive", "--model", "gemini-test",
                "--interrupt-file", str(sig), "--interrupt-baseline", "base",
                "--force-interrupt-file", str(force), "--force-interrupt-baseline", "fbase",
                "--timeout", "15",
            ],
            signal_file=force if use_force else sig,
            check=False, input="测试消息",
            text=True,
            capture_output=True,
            env={**base_env, "FAKE_AGY_MODE": mode},
            timeout=20,
        )
        return json.loads(p.stdout.strip().splitlines()[-1]), elapsed

    # 1) 只读阶段插话 -> 立即安全打断
    r1, dt1 = _run_case("readonly")
    assert r1["status"] == "interrupted" and r1["had_side_effect_tool"] is False
    assert dt1 < 4.0

    # 2) 已调用 run_command -> 普通插话不得强杀，正常完成
    r2, _ = _run_case("run_cmd_finish")
    assert r2["ok"] is True and r2["status"] == "ok"

    # 3) 已调用 run_command 但收到 /打断 强制信号 -> 立即打断并标明可能有副作用
    r3, dt3 = _run_case("run_cmd_hang", use_force=True)
    assert r3["status"] == "force_interrupted" and r3["had_side_effect_tool"] is True
    assert dt3 < 4.0


def test_chat_with_gemini_interject_layers_and_caps(router_db, tmp_path, monkeypatch):
    """验证 chat_with_gemini 三层插话：Layer 1 即时重思、Layer 2A 动作前拦截、Layer 2B 发前吞稿、/打断与上限保护。"""
    import alwayson

    _core, c = router_db
    monkeypatch.setattr(alwayson, "_compact_context_pack", lambda *a, **kw: "ctx")
    monkeypatch.setattr(alwayson, "_workspace_auto_commit", lambda *a, **kw: None)
    monkeypatch.setattr(alwayson, "owner_callname", lambda: "老大")
    monkeypatch.setattr("session_history.append", lambda *a, **kw: None)
    monkeypatch.setattr("session_history.label_auto", lambda *a, **kw: None)

    def _ok_proc(plan_obj):
        return SimpleNamespace(
            stdout=json.dumps({"ok": True, "status": "ok", "model": "gemini-4-neon-medium", "data": plan_obj, "usage": {}}),
            stderr="",
            returncode=0,
        )

    def _status_proc(status, had_se=False):
        return SimpleNamespace(
            stdout=json.dumps({"ok": False, "status": status, "model": "gemini-4-neon-medium", "error": status, "had_side_effect_tool": had_se}),
            stderr="",
            returncode=1,
        )

    # 1) Layer 1: 思考期被插话打断 -> 合并重思一次返回
    prompts_1 = []
    calls_1 = [0]

    def fake_run_1(cmd, input="", **kw):
        prompts_1.append(input)
        calls_1[0] += 1
        if calls_1[0] == 1:
            assert "--interrupt-file" in cmd
            return _status_proc("interrupted")
        return _ok_proc({"mode": "reply", "reply": "看图回答：这是 TradFi 板块", "actions": [], "need_followup": False})

    monkeypatch.setattr(alwayson.subprocess, "run", fake_run_1)
    img = "[微信收到图片] 大小：221.5 KB｜已保存路径：/data/agents/upload/x.jpg"
    drained_1 = [img]
    ictx_1 = {
        "signal_file": str(tmp_path / ".interject"),
        "signal_baseline": lambda: "b0",
        "sync_baseline": lambda: None,
        "force_file": str(tmp_path / ".force"),
        "force_baseline": lambda: "",
        "force_triggered": lambda: False,
        "peek": lambda: False,
        "drain": lambda mode: drained_1.pop(0) if drained_1 else "",
        "max_rounds": 3,
    }
    rep1 = alwayson.chat_with_gemini(
        c, "wechat-owner", "这个是什么", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "这个是什么"}],
        available_tools=[], tool_fn=lambda *a: None, workers_list=[], interject_ctx=ictx_1,
    )
    assert rep1 == "看图回答：这是 TradFi 板块"
    assert calls_1[0] == 2
    assert "这个是什么" in prompts_1[1] and img in prompts_1[1]

    # 2) Layer 2A: hop 0 运行期间收到插话，在执行 assign 动作前拦截 -> 不执行过期 assign，改按插话重思
    tool_calls = []
    calls_2 = [0]
    pending_2 = []

    def fake_run_2(cmd, input="", **kw):
        calls_2[0] += 1
        if calls_2[0] == 1:
            pending_2.append("等等别停任务，先看看 loss")
            return _ok_proc({"mode": "act", "reply": "", "actions": [{"tool": "assign", "args_json": '{"worker":"ml-train","task":"停任务"}'}], "need_followup": False})
        assert "等等别停任务" in input and "暂缓未执行" in input
        return _ok_proc({"mode": "reply", "reply": "好嘞没停，loss 正在下降", "actions": [], "need_followup": False})

    monkeypatch.setattr(alwayson.subprocess, "run", fake_run_2)
    ictx_2 = {
        "signal_file": "", "signal_baseline": lambda: "", "sync_baseline": lambda: None,
        "force_file": "", "force_baseline": lambda: "", "force_triggered": lambda: False,
        "peek": lambda: bool(pending_2),
        "drain": lambda mode: pending_2.pop(0) if pending_2 else "",
        "max_rounds": 3,
    }
    rep2 = alwayson.chat_with_gemini(
        c, "wechat-owner", "把任务停了", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "把任务停了"}],
        available_tools=[{"name": "assign", "description": "assign", "input_schema": {"properties": {}}}],
        tool_fn=lambda *a: tool_calls.append(a), workers_list=["ml-train"], interject_ctx=ictx_2,
    )
    assert rep2 == "好嘞没停，loss 正在下降"
    assert tool_calls == []

    # 3) Layer 2B: hop 0 运行期间收到图片，发消息前吞掉旧草稿并合并插话重答（模拟 run_command 跑完后发现新图）
    calls_3 = [0]
    pending_3 = []

    def fake_run_3(cmd, input="", **kw):
        calls_3[0] += 1
        if calls_3[0] == 1:
            pending_3.append(img)
            return _ok_proc({"mode": "reply", "reply": "你问的是 3456fa7c 对吧？", "actions": [], "need_followup": False})
        assert "3456fa7c" in input and img in input and "尚未发出" in input
        return _ok_proc({"mode": "reply", "reply": "明白啦，图里是欧易 TradFi", "actions": [], "need_followup": False})

    monkeypatch.setattr(alwayson.subprocess, "run", fake_run_3)
    ictx_3 = {
        "signal_file": "", "signal_baseline": lambda: "", "sync_baseline": lambda: None,
        "force_file": "", "force_baseline": lambda: "", "force_triggered": lambda: False,
        "peek": lambda: bool(pending_3),
        "drain": lambda mode: pending_3.pop(0) if pending_3 else "",
        "max_rounds": 3,
    }
    rep3 = alwayson.chat_with_gemini(
        c, "wechat-owner", "这个是什么", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "这个是什么"}],
        available_tools=[], tool_fn=lambda *a: None, workers_list=[], interject_ctx=ictx_3,
    )
    assert rep3 == "明白啦，图里是欧易 TradFi"
    assert calls_3[0] == 2

    # 4) /打断 强制中止（有副作用标志时如实提醒）
    monkeypatch.setattr(alwayson.subprocess, "run", lambda *a, **kw: _status_proc("force_interrupted", had_se=True))
    rep4 = alwayson.chat_with_gemini(
        c, "wechat-owner", "跑个长命令", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "跑个长命令"}],
        available_tools=[], tool_fn=lambda *a: None, workers_list=[], interject_ctx=ictx_1,
    )
    assert "已经立刻打断" in rep4 and "可能已经生效了一部分" in rep4

    # 5) max_rounds 上限保护：每轮运行中持续插话，最多响应 2 次后正常收口，绝不死循环
    calls_5 = [0]
    pending_5 = []

    def fake_run_5(cmd, input="", **kw):
        calls_5[0] += 1
        pending_5.append(f"又补第{calls_5[0]}句")
        return _ok_proc({"mode": "reply", "reply": f"r{calls_5[0]}", "actions": [], "need_followup": False})

    monkeypatch.setattr(alwayson.subprocess, "run", fake_run_5)
    ictx_5 = {
        "signal_file": "", "signal_baseline": lambda: "", "sync_baseline": lambda: None,
        "force_file": "", "force_baseline": lambda: "", "force_triggered": lambda: False,
        "peek": lambda: bool(pending_5),
        "drain": lambda mode: pending_5.pop(0) if pending_5 else "",
        "max_rounds": 2,
    }
    rep5 = alwayson.chat_with_gemini(
        c, "wechat-owner", "起点", "wechat",
        sysmsg="sys", messages=[{"role": "user", "content": "起点"}],
        available_tools=[], tool_fn=lambda *a: None, workers_list=[], interject_ctx=ictx_5,
    )
    assert calls_5[0] == 3 and rep5 == "r3"


def test_wechat_enqueue_signals_and_queue_interject_e2e(router_db, tmp_path, monkeypatch):
    """验证 enqueue_wechat 的 /打断 判定、边界保护与 run_wechat_queue 端到端插话落盘。"""
    core, c = router_db
    queue = tmp_path / "wechat"
    monkeypatch.setattr(core, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(
        core.xc,
        "load_config",
        lambda *a, **kw: {"channels": {"wechat_coalesce": True, "wechat_interject_enabled": True, "wechat_interject_max_rounds": 3}},
    )

    # 1) 空闲时 /打断 正常入队并答复“没有正在进行的”
    core.enqueue_wechat("/打断")
    assert len(list((queue / "pending").glob("*.json"))) == 1
    pushed = []
    monkeypatch.setattr(core.alwayson, "_push_wechat", pushed.append)
    core.run_wechat_queue(c)
    assert pushed == ["当前没有正在进行的思考或执行。"]

    # 2) 运行中（存在 .active-turn）时 /打断 只写 .force-interrupt 不入队重复消息
    (queue / ".active-turn").write_text("busy-1", encoding="utf-8")
    core.enqueue_wechat("/打断")
    assert list((queue / "pending").glob("*.json")) == []
    assert core._read_wechat_signal(".force-interrupt") != ""
    (queue / ".active-turn").unlink()

    # 3) pending 队首已有 /now 边界时，后续普通消息不得误触 .interject
    sig_before = core._read_wechat_signal(".interject")
    core.enqueue_wechat("/now")
    assert core._read_wechat_signal(".interject") == sig_before
    core.enqueue_wechat("顺便看看 4080")
    assert core._read_wechat_signal(".interject") == sig_before
    for f in (queue / "pending").glob("*.json"):
        f.unlink()

    # 4) 端到端：run_wechat_queue 跑 handle 期间收到插话，经 interject_ctx 原子合入 processing 并记录 interjects
    _write_pending_wechat(queue, "0001", "这个是什么")
    logs = []
    monkeypatch.setattr(core, "wechat_log", lambda ev, **kw: logs.append((ev, kw)))
    pushed.clear()

    def fake_handle(conn, sid, text, origin):
        ictx = core._WECHAT_INTERJECT_CTX.get()
        assert ictx is not None and (queue / ".active-turn").is_file()
        # 模拟思考中途图片入队
        core.enqueue_wechat("[微信收到图片] 大小：120 KB｜已保存路径：/data/agents/upload/live.jpg")
        assert ictx["peek"]() is True
        added = ictx["drain"]("pre_send")
        assert "live.jpg" in added
        assert ictx["peek"]() is False
        return "已合并插话图片回答"

    monkeypatch.setattr(core, "handle", fake_handle)
    core.run_wechat_queue(c)
    assert pushed == ["已合并插话图片回答"]
    assert not (queue / ".active-turn").exists()
    done_item = json.loads((queue / "done" / "0001.json").read_text(encoding="utf-8"))
    assert done_item["merged_count"] == 2
    assert done_item["interject_count"] == 1
    assert any(ev == "interject" and kw.get("mode") == "pre_send" and kw.get("added") == 1 for ev, kw in logs)
    assert any(ev == "done" and kw.get("interjects") == 1 for ev, kw in logs)


def test_agy_task_quota_guard_and_opencode_cascade(tmp_path):
    """验证正向合入的周额度 <=1% 守卫与 OpenCode V2 三级级联与四锁道共存：
    1) --quota 抓取 agy usage --json 并落盘 quota.json；
    2) 周额度 <=1% 触发 quota_guard_active，自动转交 OpenCode V2（含模型映射、--schema 抽取、不计入 agy 四锁道配额）；
    3) OPENCODE_DISABLE=1 时退回 preflight=True / status=quota_low（附 quota 字段）交由上层走 Claude API；
    4) --status 同时完整展示四锁道 + quota + opencode（含 runs_24h）；
    5) OpenCode 路径同样遵守 --interrupt-file（只读可断、写命令保护）与 --force-interrupt-file 契约。
    """
    home = tmp_path / "home"
    opt_bin = home / "opt" / "bin"
    opt_bin.mkdir(parents=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "agy-plan-settings.json").write_text("{}\n", encoding="utf-8")

    fake_agy = opt_bin / "agy"
    fake_agy.write_text(
        """#!/usr/bin/env python3
import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "usage":
    frac = float(os.environ.get("FAKE_WEEKLY_FRAC", "0.005"))
    print(json.dumps({
        "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "remaining_fraction": frac, "reset_time": "2099-01-01T00:00:00Z"},
                {"id": "gemini-5h", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-weekly", "remaining_fraction": 0.5, "reset_time": "2099-01-01T00:00:00Z"},
                {"id": "3p-5h", "remaining_fraction": 1.0},
            ]},
        ]}}
    }), flush=True)
    sys.exit(0)
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "agy-ok", "usage": {"total_tokens": 10}}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    fake_oc = opt_bin / "opencode"
    fake_oc.write_text(
        """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_OC_MODE", "schema")
model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else ""
agent = sys.argv[sys.argv.index("--agent") + 1] if "--agent" in sys.argv else ""
if mode == "schema":
    payload = {"ok": True, "echo_model": model, "echo_agent": agent}
    print(json.dumps({"sessionID": "ses_oc_1", "type": "text", "part": {"text": "```json\\n" + json.dumps(payload) + "\\n```"}}), flush=True)
    print(json.dumps({"sessionID": "ses_oc_1", "type": "step_finish", "part": {"tokens": {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 10}}}}), flush=True)
elif mode == "readonly_hang":
    print(json.dumps({"sessionID": "ses_oc_2", "type": "tool_use", "part": {"tool": "read", "state": {"status": "completed", "input": {"path": "/tmp/a"}}}}), flush=True)
    Path(os.environ["FAKE_TOOL_READY"]).touch()
    time.sleep(10)
elif mode == "bash_finish":
    print(json.dumps({"sessionID": "ses_oc_3", "type": "tool_use", "part": {"tool": "bash", "state": {"status": "completed", "input": {"command": "echo hi > result.txt"}}}}), flush=True)
    Path(os.environ["FAKE_TOOL_READY"]).touch()
    time.sleep(1.0)
    print(json.dumps({"sessionID": "ses_oc_3", "type": "text", "part": {"text": "bash-done"}}), flush=True)
elif mode == "quota_err":
    print(json.dumps({"sessionID": "ses_oc_4", "type": "error", "error": "429 quota reached, Resets in 10m"}), flush=True)
    sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_oc.chmod(0o755)

    schema_file = tmp_path / "schema.json"
    schema_file.write_text('{"type":"object","properties":{"ok":{"type":"boolean"}}}', encoding="utf-8")
    agy_task = PLANE / "agy-task"
    base_env = {**os.environ, **_guard_paths(home), "HOME": str(home), "AGENTS": str(agents), "XIAOR_HOME": str(agents)}
    base_env.pop("OPENCODE_DISABLE", None)
    base_env.pop("AGY_QUOTA_GUARD_DISABLE", None)

    # 1) --quota 抓取并落盘 quota.json，<=1% 激活守卫
    pq = subprocess.run(
        [sys.executable, str(agy_task), "--quota"],
        check=False, capture_output=True, text=True, env={**base_env, "FAKE_WEEKLY_FRAC": "0.005"}, timeout=15,
    )
    assert pq.returncode == 0
    q = json.loads(pq.stdout)
    assert q["quota_guard_active"] is True and q["gemini_weekly_pct"] == 0.5
    assert (home / ".local" / "state" / "agy-task" / "quota.json").is_file()

    # 2) 周额度守卫激活 -> 自动转交 Tier 2 OpenCode V2（不消耗 agy 四锁道配额）
    p_oc = subprocess.run(
        [
            sys.executable, str(agy_task),
            "--name", "dream-test", "--lane", "xiaor-bg", "--model", "gemini-4-neon-high",
            "--no-tools", "--schema", str(schema_file),
        ],
        check=False, input="测试转交 OpenCode", text=True, capture_output=True,
        env={**base_env, "FAKE_OC_MODE": "schema"}, timeout=15,
    )
    assert p_oc.returncode == 0
    r_oc = json.loads(p_oc.stdout.strip().splitlines()[-1])
    assert r_oc["ok"] is True and r_oc["engine"] == "opencode"
    assert r_oc["model"] == "google-ai-plan/gemini-4-neon#high"
    assert r_oc["data"] == {"ok": True, "echo_model": "google-ai-plan/gemini-4-neon#high", "echo_agent": "xiaor-notools"}
    assert r_oc["usage"]["total_tokens"] == 120

    # 3) --status 展示四锁道（OpenCode 不计入 xiaor_bg_5h）+ quota + opencode.runs_24h=1
    ps = subprocess.run([sys.executable, str(agy_task), "--status"], check=False, capture_output=True, text=True, env=base_env, timeout=15)
    assert ps.returncode == 0
    st = json.loads(ps.stdout)
    assert st["xiaor_bg_5h"] == 0 and st["selftask_5h"] == 0 and st["interactive_5h"] == 0 and st["last_5h"] == 0
    assert st["quota"]["quota_guard_active"] is True
    assert st["opencode"]["installed"] is True and st["opencode"]["available"] is True and st["opencode"]["runs_24h"] == 1

    # 4) OpenCode 路径上的只读插话安全中止 vs bash 副作用保护
    sig = tmp_path / "oc-sig"
    sig.write_text("base", encoding="utf-8")

    p_int, elapsed = _run_with_tool_interrupt(
        [
            sys.executable, str(agy_task),
            "--name", "oc-int", "--lane", "interactive", "--model", "gemini-4-neon-medium",
            "--interrupt-file", str(sig), "--interrupt-baseline", "base", "--timeout", "15",
        ],
        signal_file=sig, check=False, input="插话测试", text=True, capture_output=True,
        env={**base_env, "FAKE_OC_MODE": "readonly_hang"}, timeout=15,
    )
    r_int = json.loads(p_int.stdout.strip().splitlines()[-1])
    assert r_int["engine"] == "opencode" and r_int["status"] == "interrupted" and r_int["had_side_effect_tool"] is False
    assert elapsed < 4.0

    sig2 = tmp_path / "oc-sig2"
    sig2.write_text("base", encoding="utf-8")
    p_bash, _ = _run_with_tool_interrupt(
        [
            sys.executable, str(agy_task),
            "--name", "oc-bash", "--lane", "interactive", "--model", "gemini-4-neon-medium",
            "--interrupt-file", str(sig2), "--interrupt-baseline", "base", "--timeout", "15",
        ],
        signal_file=sig2, check=False, input="副作用保护测试", text=True, capture_output=True,
        env={**base_env, "FAKE_OC_MODE": "bash_finish"}, timeout=15,
    )
    r_bash = json.loads(p_bash.stdout.strip().splitlines()[-1])
    assert r_bash["ok"] is True and r_bash["engine"] == "opencode" and r_bash["text"] == "bash-done"

    # 5) OPENCODE_DISABLE=1 时退回 preflight=True / status=quota_low 交由上层退回 Claude API
    p_dis = subprocess.run(
        [sys.executable, str(agy_task), "--name", "tier3-test", "--lane", "selftask", "--model", "gemini-4-neon-medium"],
        check=False, input="禁用 opencode 测试", text=True, capture_output=True,
        env={**base_env, "OPENCODE_DISABLE": "1"}, timeout=15,
    )
    assert p_dis.returncode == 1
    r_dis = json.loads(p_dis.stdout.strip().splitlines()[-1])
    assert r_dis["ok"] is False and r_dis["preflight"] is True and r_dis["status"] == "quota_low"
    assert r_dis["quota"]["quota_guard_active"] is True

    # 6) OpenCode 429 写入 opencode-cooldown.json，且 --clear-cooldown 可同步清除
    p_cd = subprocess.run(
        [sys.executable, str(agy_task), "--name", "oc-429", "--lane", "batch", "--model", "gemini-4-carbon-medium"],
        check=False, input="429 测试", text=True, capture_output=True,
        env={**base_env, "FAKE_OC_MODE": "quota_err"}, timeout=15,
    )
    assert p_cd.returncode == 1
    r_cd = json.loads(p_cd.stdout.strip().splitlines()[-1])
    assert r_cd["engine"] == "opencode" and r_cd["status"] == "cooldown"
    assert (home / ".local" / "state" / "agy-task" / "opencode-cooldown.json").is_file()

    p_clr = subprocess.run([sys.executable, str(agy_task), "--clear-cooldown"], check=False, capture_output=True, text=True, env=base_env, timeout=15)
    assert p_clr.returncode == 0
    assert not (home / ".local" / "state" / "agy-task" / "opencode-cooldown.json").exists()


def test_turns_ts_migration_and_legacy_table_compat(tmp_path, monkeypatch):
    """验证旧版无 ts 列的 turns 表能无损迁移，且 alwayson 读写 helper 兼容未迁移旧表。"""
    import sqlite3

    import alwayson
    import router_core as core

    # 1) 旧表无 ts 列时，alwayson.fetch_turns / insert_turns 必须安全降级不报错
    legacy_conn = sqlite3.connect(":memory:")
    legacy_conn.execute("CREATE TABLE turns(id INTEGER PRIMARY KEY, sid TEXT, role TEXT, text TEXT)")
    alwayson.insert_turns(legacy_conn, "s0", [("user", "旧问题"), ("assistant", "旧回答")])
    rows0 = alwayson.fetch_turns(legacy_conn, "s0", limit=10)
    assert rows0 == [("user", "旧问题", None), ("assistant", "旧回答", None)]
    legacy_conn.close()

    # 2) router_core.db() 打开已有旧库时自动 ALTER TABLE ADD COLUMN ts，保留旧行并支持新行写 ts
    state_dir = tmp_path / "state_mig"
    state_dir.mkdir(parents=True)
    db_file = state_dir / "router.sqlite"
    pre = sqlite3.connect(db_file)
    pre.execute("CREATE TABLE turns(id INTEGER PRIMARY KEY, sid TEXT, role TEXT, text TEXT)")
    pre.execute("INSERT INTO turns(sid, role, text) VALUES ('s1', 'user', '历史老消息')")
    pre.commit()
    pre.close()

    monkeypatch.setattr(core, "STATE", state_dir)
    conn = core.db()
    try:
        cols = {r[1] for r in conn.execute("pragma table_info(turns)").fetchall()}
        assert "ts" in cols
        alwayson.insert_turns(conn, "s1", [("assistant", "新回复", 1797415200)])
        conn.commit()
        fetched = alwayson.fetch_turns(conn, "s1", limit=10)
        assert fetched[0] == ("user", "历史老消息", None)
        assert fetched[1] == ("assistant", "新回复", 1797415200)
    finally:
        conn.close()


def test_wechat_recent_preserves_ts_without_breaking_dedupe_and_formats_history(tmp_path, monkeypatch):
    """验证 recent_wechat() 保留 _ts 但不污染 content（确保合并去重不失效），且 _format_history_messages 正确带时间前缀。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import alwayson
    import router_core as core
    import session_history as sh

    weclaw_dir = tmp_path / "weclaw"
    logs_dir = weclaw_dir / "logs"
    logs_dir.mkdir(parents=True)
    (weclaw_dir / "router-owner.json").write_text(
        json.dumps({"User": "u1", "Account": "acc1"}), encoding="utf-8"
    )
    now_yr = datetime.now(ZoneInfo("Asia/Shanghai")).year
    ts_same_yr = f"{now_yr}-12-16T09:30:00Z"  # -> 12-16 17:30 CST
    ts_prev_yr = f"{now_yr - 1}-12-31T15:45:00Z"  # -> prev_yr-12-31 23:45 CST
    (logs_dir / "2026-12-16.jsonl").write_text(
        "\n".join([
            json.dumps({
                "ts": ts_prev_yr, "direction": "inbound", "wechat_user": "u1", "account_id": "acc1",
                "message": "去年的消息", "response": "去年的回复",
            }, ensure_ascii=False),
            json.dumps({
                "ts": ts_same_yr, "direction": "inbound", "wechat_user": "u1", "account_id": "acc1",
                "message": "刚才的问题", "response": "刚才的回复",
            }, ensure_ascii=False),
            json.dumps({
                "ts": ts_same_yr, "direction": "inbound", "wechat_user": "u1", "account_id": "acc1",
                "message": "本次刚发的消息",
            }, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sh.xc, "resolve_path", lambda _cfg, _k, _d: weclaw_dir)

    msgs = sh.recent_wechat()
    assert len(msgs) == 5
    assert msgs[-1]["content"] == "本次刚发的消息"
    assert msgs[-1]["_ts"] == ts_same_yr

    # 去重仍可精确移除本次输入
    core._strip_current_wechat_turns(msgs, "本次刚发的消息", ["本次刚发的消息"])
    assert len(msgs) == 4
    assert msgs[-1]["content"] == "刚才的回复"

    # 格式化历史带出时间（同年 MM-DD HH:MM，跨年 YYYY-MM-DD HH:MM，无时间则平滑省略）
    msgs.append({"role": "user", "content": "无时间戳老消息"})
    formatted = alwayson._format_history_messages(msgs)
    assert f"[{now_yr - 1}-12-31 23:45] 用户：去年的消息" in formatted
    assert "[12-16 17:30] 用户：刚才的问题" in formatted
    assert "[12-16 17:30] 小r：刚才的回复" in formatted
    assert "\n\n用户：无时间戳老消息" in formatted


def test_router_claude_fallback_injects_time_and_strips_internal_ts_key(router_db, tmp_path, monkeypatch):
    """验证小r 走 Claude 兜底通道时：system 含当前时间、messages 严格不含 _ts（防 400）、历史 user 带时间前缀且不给 assistant/当前条加前缀。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import alwayson
    import session_history as sh

    core_mod, c = router_db
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r测试人设\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("测试指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    monkeypatch.setattr(core_mod, "workers", list)
    monkeypatch.setenv("ROUTER_BACKEND", "claude")

    tz_sh = ZoneInfo("Asia/Shanghai")
    now_yr = datetime.now(tz_sh).year
    hist_ts = int(datetime(now_yr, 12, 16, 10, 15, tzinfo=tz_sh).timestamp())
    alwayson.insert_turns(c, "sid-fb", [("user", "上午问的事", hist_ts), ("assistant", "上午回的话", hist_ts + 30)])
    c.commit()

    captured = {}

    def fake_model_request(cfg, headers, body, **kwargs):
        captured["body"] = body
        return {"content": [{"type": "text", "text": "好的收到"}], "stop_reason": "end_turn"}

    monkeypatch.setattr(sh, "model_request", fake_model_request)

    reply = core_mod.ask(c, "sid-fb", "现在几点了", "mac")
    assert reply == "好的收到"

    body = captured["body"]
    assert "## 当前时间\n当前时间：" in body["system"]
    assert "回复正文不要模仿输出时间前缀" in body["system"]
    sent_msgs = body["messages"]
    assert all(set(m.keys()) == {"role", "content"} for m in sent_msgs)
    assert sent_msgs[0] == {"role": "user", "content": "[12-16 10:15] 上午问的事"}
    assert sent_msgs[1] == {"role": "assistant", "content": "上午回的话"}
    assert sent_msgs[2] == {"role": "user", "content": "现在几点了"}

    # 新回合落盘后 turns 带有效时间戳
    saved = alwayson.fetch_turns(c, "sid-fb", limit=10)
    assert len(saved) == 4
    assert saved[-2][1] == "现在几点了" and isinstance(saved[-2][2], int) and saved[-2][2] > 0
    assert saved[-1][1] == "好的收到" and isinstance(saved[-1][2], int) and saved[-1][2] >= saved[-2][2]


def test_db_concurrent_ts_migration_and_pragma_error_not_swallowed(tmp_path, monkeypatch):
    """P1-1 & P2-1: 并发打开旧库迁移 ts 列不抛 duplicate column；_turns_has_ts 不静默吞掉非缺列 DB 异常。"""
    import sqlite3
    import threading

    import alwayson
    import router_core as core

    state_dir = tmp_path / "state_conc"
    state_dir.mkdir(parents=True)
    db_file = state_dir / "router.sqlite"
    pre = sqlite3.connect(db_file)
    pre.execute("CREATE TABLE turns(id INTEGER PRIMARY KEY, sid TEXT, role TEXT, text TEXT)")
    pre.execute("INSERT INTO turns(sid, role, text) VALUES ('s1', 'user', '旧记录')")
    pre.commit()
    pre.close()

    monkeypatch.setattr(core, "STATE", state_dir)
    barrier = threading.Barrier(4)
    errs = []

    def _worker():
        try:
            barrier.wait(timeout=5)
            conn = core.db()
            conn.close()
        except Exception as exc:  # noqa: BLE001 - collect all thread failures for assertion
            errs.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errs == []

    # _turns_has_ts 遇到真实数据库异常（如连接已关闭）必须向上抛出，不得静默返回 False
    closed = sqlite3.connect(":memory:")
    closed.close()
    with pytest.raises(sqlite3.ProgrammingError):
        alwayson._turns_has_ts(closed)


def test_interject_preserved_on_claude_fallback_and_no_double_assign_on_turns_lock(router_db, tmp_path, monkeypatch):
    """P0-1 & P0-2:
    1) Gemini 消费插话“更正，不要安排A”后异常回退 Claude，Claude 与 turns 必须收到更正后的最新指令；
    2) Gemini 已执行写工具（派工）后，即使 turns 写锁失败也绝不回退 Claude 重复派工，且无残留未决事务。
    """
    import sqlite3
    import subprocess

    import alwayson
    import session_history as sh

    core_mod, c = router_db
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r测试人设\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("测试指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    monkeypatch.setattr(core_mod, "workers", lambda: ["ml-train"])
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")
    monkeypatch.setattr(sh, "recent_wechat", list)

    # --- 场景 1 (P0-1): Gemini 在 pre_hop 消费插话，随后 agy-task 报 busy -> 回退 Claude ---
    interject_pending = ["更正，不要安排A"]
    ictx = {
        "signal_file": "",
        "signal_baseline": lambda: "",
        "sync_baseline": lambda: None,
        "force_file": "",
        "force_baseline": lambda: "",
        "force_triggered": lambda: False,
        "peek": lambda: bool(interject_pending),
        "drain": lambda _mode="": interject_pending.pop(0) if interject_pending else "",
        "max_rounds": 3,
    }
    monkeypatch.setattr(
        alwayson.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 1, stdout=json.dumps({"ok": False, "status": "busy", "preflight": True, "error": "busy"}), stderr=""
        ),
    )
    captured_claude = {}

    def fake_claude(cfg, headers, body, **kwargs):
        captured_claude["body"] = body
        return {"content": [{"type": "text", "text": "好的，已取消不安排A"}], "stop_reason": "end_turn"}

    monkeypatch.setattr(sh, "model_request", fake_claude)
    ij_tok = core_mod._WECHAT_INTERJECT_CTX.set(ictx)
    try:
        ans = core_mod.ask(c, "sid-p01", "安排A", "wechat")
    finally:
        core_mod._WECHAT_INTERJECT_CTX.reset(ij_tok)
    assert ans == "好的，已取消不安排A"
    assert "更正，不要安排A" in captured_claude["body"]["messages"][-1]["content"]
    saved1 = alwayson.fetch_turns(c, "sid-p01", limit=4)
    assert "更正，不要安排A" in saved1[-2][1]

    # --- 场景 2 (P0-2): Gemini 已执行 assign 副作用，随后 insert_turns 持续遇锁 -> 绝不回退 Claude 重复派工 ---
    dispatch_calls = []
    monkeypatch.setattr(core_mod, "dispatch", lambda _c, w, task, origin: (dispatch_calls.append((w, task)), "20261216-180000-job1")[1])
    monkeypatch.setattr(
        alwayson.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0,
            stdout=json.dumps({
                "ok": True,
                "model": "gemini-4-neon-medium",
                "data": {
                    "mode": "act",
                    "reply": "已安排给 ml-train",
                    "actions": [{"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "跑实验"})}],
                    "need_followup": False,
                },
            }, ensure_ascii=False),
            stderr="",
        ),
    )
    claude_called = []
    monkeypatch.setattr(sh, "model_request", lambda *a, **kw: (claude_called.append(True), {"content": [{"type": "text", "text": "dup"}]})[1])
    monkeypatch.setattr(alwayson, "insert_turns", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))

    ans2 = core_mod.ask(c, "sid-p02", "帮我派工", "mac")
    assert "20261216-180000-job1" in ans2
    assert len(dispatch_calls) == 1
    assert claude_called == []
    assert not getattr(c, "in_transaction", False)


def test_wechat_dedupe_bounds_and_slash_router_prefix_and_fallback_context(router_db, tmp_path, monkeypatch):
    """P1-2 & P1-5:
    1) 连续两条不同时间的“好”仅去重本次 1 条，不误删更早的“好”；
    2) /router 时间 去前缀后仍能匹配原始日志条目准确去重；
    3) 末级 fallback_chat_with_gemini 完整保留微信历史、复核清单与原始接收时间，主通道 turns 不存复核原清单 JSON。
    """
    import subprocess

    import alwayson
    import session_history as sh

    core_mod, c = router_db
    # 1) 两条不同时间的“好”
    t_old = "2026-12-16T08:00:00Z"
    t_now = "2026-12-16T10:00:00Z"
    rec_now = alwayson.parse_ts_epoch(t_now)
    hist = [
        {"role": "user", "content": "好", "_ts": t_old},
        {"role": "user", "content": "好", "_ts": t_now},
    ]
    core_mod._strip_current_wechat_turns(hist, "好", ["好"], received_ts=rec_now)
    assert len(hist) == 1 and hist[0]["_ts"] == t_old

    # 2) /router 时间 原始分片去重
    hist_cmd = [
        {"role": "user", "content": "上一个问题", "_ts": t_old},
        {"role": "assistant", "content": "上一次回复", "_ts": t_old},
        {"role": "user", "content": "/router 时间", "_ts": t_now},
    ]
    core_mod._strip_current_wechat_turns(hist_cmd, "时间", ["/router 时间"], received_ts=rec_now)
    assert len(hist_cmd) == 2 and hist_cmd[-1]["content"] == "上一次回复"

    # 3) 末级兜底保留微信历史 + 复核清单 + 原始 user_ts
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    monkeypatch.setattr(core_mod, "workers", list)
    monkeypatch.setenv("ROUTER_BACKEND", "claude")
    monkeypatch.setattr(sh, "recent_wechat", lambda: [
        {"role": "assistant", "content": "主动提醒：清单1号待拍板", "_ts": t_old},
        {"role": "user", "content": "核对一下", "_ts": t_now},
    ])
    monkeypatch.setattr(sh, "model_request", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("claude 502")))

    captured_fallback = {}

    def fake_agy_fallback(cmd, **kw):
        captured_fallback["input"] = kw.get("input", "")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "text": "核对结论OK"}), stderr="")

    monkeypatch.setattr(alwayson.subprocess, "run", fake_agy_fallback)
    recv_tok = core_mod._TURN_RECEIVED_TS.set(rec_now)
    try:
        out = core_mod.ask(
            c, "sid-fb-wx", "核对一下", "wechat",
            review=[{"上条微信序号": "1", "事项": "审批任务X"}],
        )
    finally:
        core_mod._TURN_RECEIVED_TS.reset(recv_tok)
    assert "核对结论OK" in out
    assert "主动提醒：清单1号待拍板" in captured_fallback["input"]
    assert "审批任务X" in captured_fallback["input"]
    assert "当前时间：" in captured_fallback["input"]
    saved_fb = alwayson.fetch_turns(c, "sid-fb-wx", limit=4)
    assert saved_fb[-2] == ("user", "核对一下", int(rec_now))


def test_real_dispatch_jobs_lock_prevents_replay_and_clears_tx(tmp_path, monkeypatch):
    """P0-A: 保留真实 dispatch()，仅 mock ctl()，用双连接真实 SQLite 写锁验证 jobs 写锁后同轮 Gemini 与跨模型 Claude 均不二次派工。"""
    import sqlite3
    import subprocess

    import alwayson
    import router_core as core
    import session_history as sh

    state_dir = tmp_path / "state_lock"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(core, "STATE", state_dir)
    monkeypatch.setattr(core, "ROOT", tmp_path)
    monkeypatch.setattr(core, "BOARD", tmp_path / "board")
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "PERSONA", persona)
    monkeypatch.setattr(core, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core, "CONF", conf_dir)
    monkeypatch.setattr(core, "workers", lambda: ["ml-train"])
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")

    c_main = core.db()
    c_main.execute("PRAGMA busy_timeout = 50")
    c_lock = sqlite3.connect(state_dir / "router.sqlite", timeout=0.05)
    c_lock.isolation_level = None

    started_jobs = []

    def fake_ctl(*args, **kw):
        jid = f"20261216-18000{len(started_jobs) + 1}-j{len(started_jobs) + 1}"
        started_jobs.append((args, kw.get("prompt", ""), jid))
        return {"ok": True, "job": jid}

    monkeypatch.setattr(core, "ctl", fake_ctl)
    monkeypatch.setattr(core.time, "sleep", lambda _s: None)
    monkeypatch.setattr(alwayson.time, "sleep", lambda _s: None)
    monkeypatch.setattr(alwayson, "live_state", lambda *_a, **_kw: "live-snap")

    # Gemini hop0 调 assign -> 真实 dispatch() 拿到 J1 后写 jobs 遇 c_lock 锁 -> hop1 试图再次 assign 必须被拦，且报错退出后不回退 Claude
    call_n = [0]

    def fake_agy_run(cmd, **kw):
        # 仅拦截 agy-task，防止其他子命令（如 world-state/git）消耗模拟次数
        if not cmd or "agy-task" not in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        call_n[0] += 1
        if call_n[0] == 1:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "model": "gemini-4-neon-medium",
                    "data": {
                        "mode": "act", "reply": "", "need_followup": True,
                        "actions": [{"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "任务1"})}],
                    },
                }, ensure_ascii=False), stderr="",
            )
        if call_n[0] == 2:
            # hop1 试图重复派同一个 worker，必须被 assigned_workers 拦掉
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "model": "gemini-4-neon-low",
                    "data": {
                        "mode": "act", "reply": "", "need_followup": True,
                        "actions": [{"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "任务1重试"})}],
                    },
                }, ensure_ascii=False), stderr="",
            )
        # synth 直接抛异常，覆盖 ask() 外层在 mutated=True 时绝不回退 Claude 的防重分支
        raise RuntimeError("synth transport broken")

    monkeypatch.setattr(alwayson.subprocess, "run", fake_agy_run)
    claude_hits = []
    monkeypatch.setattr(sh, "model_request", lambda *a, **kw: (claude_hits.append(True), {"content": [{"type": "text", "text": "x"}]})[1])

    c_lock.execute("BEGIN IMMEDIATE")
    try:
        ans = core.ask(c_main, "sid-jobs-lock", "帮我派活", "mac")
        assert not c_main.in_transaction
    finally:
        c_lock.execute("ROLLBACK")

    # 确认唯一启动的是首次“任务1”，且 hop1“任务1重试”与 Claude 回退均被拦截
    assert len(started_jobs) == 1
    assert started_jobs[0][0][0] == "start" and started_jobs[0][1] == "任务1"
    assert claude_hits == []
    assert "已经执行了一部分动作" in ans
    assert started_jobs[0][2] in ans and "本地登记失败" in ans

    # P1-5: 非 OperationalError（例如重复 job_id 触发 IntegrityError）也必须回滚事务且不锁死第二连接
    c_main.execute("insert into jobs(id,worker,origin) values('DUP-J1','ml-train','mac')")
    c_main.commit()
    monkeypatch.setattr(core, "ctl", lambda *_a, **_kw: {"ok": True, "job": "DUP-J1"})
    with pytest.raises(core.SideEffectCommitError) as ei:
        core.dispatch(c_main, "ml-train", "重复ID测试", "mac")
    assert ei.value.job_id == "DUP-J1"
    assert not c_main.in_transaction
    # 验证第二连接可立刻正常写入，无残留写锁
    c_lock.execute("BEGIN IMMEDIATE")
    c_lock.execute("ROLLBACK")
    c_lock.close()
    c_main.close()


def test_wechat_queue_e2e_unlink_fail_force_interrupt_stale_batch_and_tz_timer(router_db, tmp_path, monkeypatch):
    """P0-1, P0-2, P1-1, P1-3, P1-4 完整链路测试：
    1) 插话 pending unlink 失败后跨 runner 重跑 0 重放，且 os.replace 失败不污染共享 item；
    2) Gemini 同批 [read_file, assign] 第 1 工具期间触发 /打断 -> assign 0 次执行；
    3) Claude 兜底返回 tool_use(assign) 前打断 -> 0 次派工；末级兜底期间打断 -> turns 仅增 2 行；
    4) 积压 >300s 微信分片且穿插主动提醒时精准去重（保留提醒、不重复甲/乙），以及从小3切回小r (/router 时间) 去重；
    5) 同轮推理期间配置切时区（上海->UTC），set_timer 仍严格按本轮固定上海时区解析。
    """
    import subprocess
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import alwayson
    import session_history as sh

    core_mod, c = router_db
    queue = tmp_path / "wechat_e2e"
    monkeypatch.setattr(core_mod, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core_mod, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "workers", lambda: ["ml-train"])
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(core_mod.alwayson, "_push_wechat", lambda _t: None)
    monkeypatch.setattr(alwayson, "live_state", lambda *_a, **_kw: "live-snap")
    monkeypatch.setattr(sh, "recent_wechat", list)

    # --- 1) P0-1a: 插话 pending unlink 失败，保留残留文件连续跑两次 run_wechat_queue 验证跨 runner 0 重放 ---
    (queue / "pending").mkdir(parents=True)
    (queue / "pending" / "0001.json").write_text(
        json.dumps({"id": "0001", "text": "安排A", "received": 1797415200.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    orig_unlink = Path.unlink

    def flaky_unlink(self, *a, **kw):
        if self.name == "0003.json" and self.parent.name == "pending":
            raise PermissionError("simulated unlink error")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")

    agy_calls = [0]

    def fake_agy_interject(cmd, **kw):
        if not cmd or "agy-task" not in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            (queue / "pending" / "0002.json").write_text(
                json.dumps({"id": "0002", "text": "取消安排A", "received": 1797415205.0}, ensure_ascii=False),
                encoding="utf-8",
            )
            (queue / "pending" / "0003.json").write_text(
                json.dumps({"id": "0003", "text": "等通知", "received": 1797415206.0}, ensure_ascii=False),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": False, "status": "interrupted"}), stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "status": "busy", "preflight": True}), stderr="")

    monkeypatch.setattr(alwayson.subprocess, "run", fake_agy_interject)
    claude_seen = []

    def fake_claude_p0b(cfg, headers, body, **kw):
        claude_seen.append(body["messages"][-1]["content"])
        return {"content": [{"type": "text", "text": "好的已取消A，等通知"}], "stop_reason": "end_turn"}

    monkeypatch.setattr(sh, "model_request", fake_claude_p0b)
    core_mod.run_wechat_queue(c)
    assert len(claude_seen) == 1
    assert "取消安排A" in claude_seen[0] and "等通知" in claude_seen[0]
    assert (queue / "pending" / "0003.json").exists()
    # 第二次全新 runner 启动（不删残留 0003.json），绝不重复消费！
    core_mod.run_wechat_queue(c)
    assert len(claude_seen) == 1
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    if (queue / "pending" / "0003.json").exists():
        (queue / "pending" / "0003.json").unlink()

    # --- 1b) P0-1b: _append_wechat_interjection 中 os.replace 失败不污染共享 item ---
    proc_sample = queue / "processing" / "sample.json"
    proc_sample.parent.mkdir(parents=True, exist_ok=True)
    shared_item = {"id": "s1", "text": "安排A", "raw_texts": ["安排A"], "received": 1797415200.0}
    proc_sample.write_text(json.dumps(shared_item, ensure_ascii=False), encoding="utf-8")
    f_ij = queue / "pending" / "0009.json"
    f_ij.write_text(json.dumps({"id": "0009", "text": "取消A", "received": 1797415210.0}, ensure_ascii=False), encoding="utf-8")
    orig_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        core_mod._append_wechat_interjection(
            proc_sample, shared_item, [f_ij], [{"id": "0009", "text": "取消A", "_received": 1797415210.0}]
        )
    monkeypatch.setattr(os, "replace", orig_replace)
    assert shared_item["text"] == "安排A" and "interject_count" not in shared_item
    proc_sample.unlink()
    f_ij.unlink()

    # --- 2) P0-2: Gemini 同批 [read_file, assign] 第 1 工具期间触发 /打断 -> assign 0 次执行 ---
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    (queue / "pending" / "0011.json").write_text(
        json.dumps({"id": "0011", "text": "先看文件再派工", "received": 1797415250.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    ctl_calls_gem = []
    monkeypatch.setattr(core_mod, "ctl", lambda *a, **kw: (ctl_calls_gem.append(a), {"ok": True, "job": "J-GEM-NO"})[1])
    orig_read_tool = core_mod.read_tool

    def read_then_force_interrupt(name, args):
        core_mod._touch_wechat_signal(".force-interrupt", "force-mid-batch")
        return {"text": "hello"}

    monkeypatch.setattr(core_mod, "read_tool", read_then_force_interrupt)
    monkeypatch.setattr(
        alwayson.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0,
            stdout=json.dumps({
                "ok": True, "model": "gemini-4-neon-medium",
                "data": {
                    "mode": "act", "reply": "", "need_followup": True,
                    "actions": [
                        {"tool": "read_file", "args_json": json.dumps({"path": str(tmp_path / "note.txt")})},
                        {"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "不应启动"})},
                    ],
                },
            }, ensure_ascii=False), stderr="",
        ),
    )
    pushed_gem_int = []
    monkeypatch.setattr(core_mod.alwayson, "_push_wechat", pushed_gem_int.append)
    core_mod.run_wechat_queue(c)
    monkeypatch.setattr(core_mod, "read_tool", orig_read_tool)
    assert ctl_calls_gem == []
    assert any("已经停掉" in p or "打断" in p for p in pushed_gem_int)

    # --- 3) P0-C & P1-1: Claude 返回 tool_use(assign) 前触发 /打断 -> 0 次派工；末级兜底期间打断 -> turns 仅增 2 行 ---
    monkeypatch.setenv("ROUTER_BACKEND", "claude")
    (queue / "pending" / "0012.json").write_text(
        json.dumps({"id": "0012", "text": "帮我派个活", "received": 1797415300.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    ctl_calls = []
    monkeypatch.setattr(core_mod, "ctl", lambda *a, **kw: (ctl_calls.append(a), {"ok": True, "job": "J-NO"})[1])

    def fake_claude_then_interrupt(cfg, headers, body, **kw):
        core_mod._touch_wechat_signal(".force-interrupt", "force-now")
        return {
            "content": [{"type": "tool_use", "id": "tu1", "name": "assign", "input": {"worker": "ml-train", "task": "不应执行"}}],
            "stop_reason": "tool_use",
        }

    monkeypatch.setattr(sh, "model_request", fake_claude_then_interrupt)
    pushed_p0c = []
    monkeypatch.setattr(core_mod.alwayson, "_push_wechat", pushed_p0c.append)
    core_mod.run_wechat_queue(c)
    assert ctl_calls == []
    assert any("已经停掉" in p or "打断" in p for p in pushed_p0c)

    # 末级 fallback_chat_with_gemini 期间触发 /打断：turns 仅增 2 行（不写入未送达的模型回复）
    turns_before = c.execute("select count(*) from turns where sid='wechat-owner'").fetchone()[0]
    (queue / "pending" / "0013.json").write_text(
        json.dumps({"id": "0013", "text": "测试末级打断", "received": 1797415310.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(sh, "model_request", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("claude 502")))

    def fake_agy_fb_interrupt(cmd, **kw):
        core_mod._touch_wechat_signal(".force-interrupt", "force-fb")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "text": "不应落盘的回答"}), stderr="")

    monkeypatch.setattr(alwayson.subprocess, "run", fake_agy_fb_interrupt)
    core_mod.run_wechat_queue(c)
    turns_after = c.execute("select count(*) from turns where sid='wechat-owner'").fetchall()
    assert turns_after[0][0] == turns_before + 2
    latest_rows = c.execute("select role, text from turns where sid='wechat-owner' order by id desc limit 2").fetchall()
    assert all("不应落盘的回答" not in r[1] for r in latest_rows)

    # --- 4) P1-3: 积压 >300s 微信分片且中间穿插主动提醒时精准去重（保留主动提醒、不重复甲/乙）+ 小3切回小r ---
    t_a = 1797415200.0  # 18:00
    t_b = 1797415560.0  # 18:06 (+360s)
    iso_a = datetime.fromtimestamp(t_a, tz=ZoneInfo("UTC")).isoformat()
    iso_mid = datetime.fromtimestamp(t_a + 60, tz=ZoneInfo("UTC")).isoformat()
    iso_b = datetime.fromtimestamp(t_b, tz=ZoneInfo("UTC")).isoformat()
    (queue / "pending" / "0020.json").write_text(
        json.dumps({"id": "0020", "text": "甲", "received": t_a}, ensure_ascii=False), encoding="utf-8"
    )
    (queue / "pending" / "0021.json").write_text(
        json.dumps({"id": "0021", "text": "乙", "received": t_b}, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(sh, "recent_wechat", lambda: [
        {"role": "user", "content": "早前话题", "_ts": "2026-12-16T08:00:00Z"},
        {"role": "assistant", "content": "早前回复", "_ts": "2026-12-16T08:01:00Z"},
        {"role": "user", "content": "甲", "_ts": iso_a},
        {"role": "assistant", "content": "主动提醒：卡空了", "_ts": iso_mid, "_proactive": True},
        {"role": "user", "content": "乙", "_ts": iso_b},
    ])
    captured_batch = {}

    def fake_claude_batch(cfg, headers, body, **kw):
        captured_batch["messages"] = body["messages"]
        return {"content": [{"type": "text", "text": "收到甲乙"}], "stop_reason": "end_turn"}

    monkeypatch.setattr(sh, "model_request", fake_claude_batch)
    core_mod.run_wechat_queue(c)
    # 历史保留早前 2 条 + 穿插的主动提醒 1 条 + 本次合并 1 条 = 4 条，且不含独立的 甲 / 乙
    assert len(captured_batch["messages"]) == 4
    assert captured_batch["messages"][2]["content"] == "主动提醒：卡空了"
    assert captured_batch["messages"][-1]["content"] == "甲\n\n乙"

    # 从小3持续模式同步发 /router 时间 切回小r
    core_mod.save(c, "wechat-target", "xiao3")
    monkeypatch.setattr(sh, "recent_wechat", lambda: [
        {"role": "user", "content": "旧问题", "_ts": "2026-12-16T08:00:00Z"},
        {"role": "assistant", "content": "旧回答", "_ts": "2026-12-16T08:01:00Z"},
        {"role": "user", "content": "/router 时间", "_ts": iso_b},
    ])
    captured_switch = {}
    monkeypatch.setattr(sh, "model_request", lambda cfg, h, body, **kw: (captured_switch.setdefault("messages", body["messages"]), {"content": [{"type": "text", "text": "18:06"}], "stop_reason": "end_turn"})[1])
    recv_tok = core_mod._TURN_RECEIVED_TS.set(t_b)
    try:
        core_mod.handle(c, "wechat-owner", "/router 时间", "wechat")
    finally:
        core_mod._TURN_RECEIVED_TS.reset(recv_tok)
    assert len(captured_switch["messages"]) == 3
    assert captured_switch["messages"][-1]["content"] == "时间"

    # --- 5) P1-4: 同轮推理中途配置由上海切至 UTC，本轮 set_timer 仍严格按本轮固定上海时区解析 ---
    tz_box = {"tz": ZoneInfo("Asia/Shanghai")}
    monkeypatch.setattr(core_mod.xc, "get_tz", lambda *_a, **_kw: tz_box["tz"])
    monkeypatch.setattr(alwayson.xc, "get_tz", lambda *_a, **_kw: tz_box["tz"])
    monkeypatch.setattr(sh, "recent_wechat", list)
    claude_step = [0]

    def fake_claude_tz_switch(cfg, headers, body, **kw):
        claude_step[0] += 1
        if claude_step[0] == 1:
            assert "+0800" in body["system"]
            # 推理中途模拟配置被切到 UTC
            tz_box["tz"] = ZoneInfo("UTC")
            return {
                "content": [{
                    "type": "tool_use", "id": "tu-tz", "name": "set_timer",
                    "input": {"when": "2027-01-01 10:00", "note": "同轮时区一致性", "kind": "remind"},
                }],
                "stop_reason": "tool_use",
            }
        return {"content": [{"type": "text", "text": "已定好"}], "stop_reason": "end_turn"}

    monkeypatch.setattr(sh, "model_request", fake_claude_tz_switch)
    core_mod.ask(c, "sid-tz-pin", "定个2027年元旦上午10点提醒", "mac")
    due_val = c.execute("select due_at from router_timers where note='同轮时区一致性'").fetchone()[0]
    assert due_val == int(datetime(2027, 1, 1, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


def test_wechat_recovery_matrix_eio_sqlite_fallback_and_midbatch_audit(router_db, tmp_path, monkeypatch):
    """P0-1, P0-2, P1-2, P1-3, P1-4 补强测试矩阵：
    1) processing 恢复：同名异内容 pending 不被误删；旧版无 merged_sigs 批次 unlink 失败后不重放；
    2) 指纹读取单次 EIO 跳过残留而不当成新消息消费；
    3) 微信日志为空回退 SQLite 历史时，连续两轮同文“好”不误删上一轮用户原话；
    4) Gemini 同批首个写工具后收到打断，hist_append 保留已执行工具（含 job_id）的审计记录。
    """
    import hashlib
    import subprocess

    import alwayson
    import session_history as sh

    core_mod, c = router_db
    queue = tmp_path / "wechat_matrix"
    for sub in ("pending", "processing", "done"):
        (queue / sub).mkdir(parents=True)
    monkeypatch.setattr(core_mod, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core_mod, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "workers", lambda: ["ml-train"])
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: None)
    monkeypatch.setattr(alwayson, "live_state", lambda *_a, **_kw: "live-snap")

    # --- 1a) 新版 processing 同名异内容 pending 绝不误删 ---
    old_sig = hashlib.sha256(b'{"id":"m1","text":"old"}').hexdigest()
    (queue / "processing" / "m1.json").write_text(
        json.dumps({"id": "m1", "text": "old", "merged_files": ["m1.json"], "merged_sigs": {"m1.json": old_sig}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "m1.json").write_text(
        json.dumps({"id": "m1", "text": "全新的同名指令", "received": 1797416000.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    handled_texts = []
    orig_handle = core_mod.handle
    monkeypatch.setattr(core_mod, "handle", lambda conn, sid, txt, orig: (handled_texts.append(txt), f"ok:{txt}")[1])
    core_mod.run_wechat_queue(c)
    assert handled_texts == ["全新的同名指令"]

    # --- 1b) 旧版无 merged_sigs 批次恢复时 unlink 失败，绝不二次进入 handle() ---
    handled_texts.clear()
    legacy_payload = json.dumps({"id": "leg1", "text": "安排A", "received": 1797416100.0}, ensure_ascii=False)
    (queue / "processing" / "leg1.json").write_text(
        json.dumps({
            "id": "leg1", "merged_ids": ["leg1", "leg2"], "merged_files": ["leg1.json", "leg2.json"],
            "merged_count": 2, "raw_texts": ["安排A", "取消A"], "text": "安排A\n\n取消A",
            "received": 1797416100.0, "last_received": 1797416105.0,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "leg1.json").write_text(legacy_payload, encoding="utf-8")
    orig_unlink = Path.unlink

    def block_leg1_unlink(self, *a, **kw):
        if self.name == "leg1.json" and self.parent.name == "pending":
            raise PermissionError("blocked")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", block_leg1_unlink)
    core_mod.run_wechat_queue(c)
    assert handled_texts == []

    # --- 2) P0-2: 指纹读取 EIO 时跳过残留，绝不当成新消息重放 ---
    orig_sig_strict = core_mod._pending_file_sig_strict
    monkeypatch.setattr(
        core_mod,
        "_pending_file_sig_strict",
        lambda p: ("", False) if p.name == "leg1.json" else orig_sig_strict(p),
    )
    core_mod.run_wechat_queue(c)
    assert handled_texts == []
    monkeypatch.setattr(core_mod, "_pending_file_sig_strict", orig_sig_strict)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    if (queue / "pending" / "leg1.json").exists():
        (queue / "pending" / "leg1.json").unlink()
    monkeypatch.setattr(core_mod, "handle", orig_handle)

    # --- 3) P1-2: 微信日志为空回退 SQLite 历史时，连续两轮同文“好”不误删上轮用户原话 ---
    monkeypatch.setenv("ROUTER_BACKEND", "claude")
    monkeypatch.setattr(sh, "recent_wechat", list)
    t_prev = 1797417000
    alwayson.insert_turns(c, "sid-sql-fb", [("user", "好", t_prev), ("assistant", "已安排任务A", t_prev + 5)])
    c.commit()
    captured_sql = {}
    monkeypatch.setattr(
        sh,
        "model_request",
        lambda cfg, h, body, **kw: (captured_sql.setdefault("messages", body["messages"]), {"content": [{"type": "text", "text": "收到"}], "stop_reason": "end_turn"})[1],
    )
    recv_tok = core_mod._TURN_RECEIVED_TS.set(t_prev + 80)
    try:
        core_mod.ask(c, "sid-sql-fb", "好", "wechat")
    finally:
        core_mod._TURN_RECEIVED_TS.reset(recv_tok)
    assert len(captured_sql["messages"]) == 3
    assert captured_sql["messages"][0]["role"] == "user" and captured_sql["messages"][0]["content"].endswith("好")
    assert captured_sql["messages"][1] == {"role": "assistant", "content": "已安排任务A"}
    assert captured_sql["messages"][2] == {"role": "user", "content": "好"}

    # --- 4) P1-4: Gemini 同批首个派工工具执行完后触发打断，hist_append 保留带 job_id 的工具审计记录 ---
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")
    hist_records = []
    monkeypatch.setattr(sh, "append", lambda sid, title, rows, **kw: hist_records.extend(rows))
    monkeypatch.setattr(sh, "label_auto", lambda *_a, **_kw: None)
    (queue / "pending" / "m_audit.json").write_text(
        json.dumps({"id": "m_audit", "text": "派个工顺便看状态", "received": 1797417200.0}, ensure_ascii=False),
        encoding="utf-8",
    )

    def fake_ctl_then_interrupt(*a, **kw):
        core_mod._touch_wechat_signal(".force-interrupt", "force-after-job")
        return {"ok": True, "job": "20261216-184500-audit1"}

    monkeypatch.setattr(core_mod, "ctl", fake_ctl_then_interrupt)
    second_tool_called = []
    orig_read_tool = core_mod.read_tool
    monkeypatch.setattr(core_mod, "read_tool", lambda *a, **kw: (second_tool_called.append(True), {"text": "x"})[1])
    monkeypatch.setattr(
        alwayson.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0,
            stdout=json.dumps({
                "ok": True, "model": "gemini-4-neon-medium",
                "data": {
                    "mode": "act", "reply": "", "need_followup": True,
                    "actions": [
                        {"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "跑审计任务"})},
                        {"tool": "read_file", "args_json": json.dumps({"path": str(tmp_path / "x.txt")})},
                    ],
                },
            }, ensure_ascii=False), stderr="",
        ),
    )
    core_mod.run_wechat_queue(c)
    monkeypatch.setattr(core_mod, "read_tool", orig_read_tool)
    assert second_tool_called == []
    assert any("20261216-184500-audit1" in json.dumps(r, ensure_ascii=False) for r in hist_records)

    # --- 5) P1-1 & P1-3: 账本保存全程持有 wechat 锁；首工具已执行后插话替换失败时如实回报副作用且不诱导重发 ---
    import contextlib
    lock_held = [False]
    save_lock_states = []
    orig_lock = core_mod.lock
    orig_save_ledger = core_mod._save_consumed_pending_files

    @contextlib.contextmanager
    def tracked_lock(name):
        with orig_lock(name):
            if name == "wechat":
                lock_held[0] = True
            try:
                yield
            finally:
                if name == "wechat":
                    lock_held[0] = False

    def tracked_save(cm):
        save_lock_states.append(lock_held[0])
        return orig_save_ledger(cm)

    monkeypatch.setattr(core_mod, "lock", tracked_lock)
    monkeypatch.setattr(core_mod, "_save_consumed_pending_files", tracked_save)

    (queue / "pending" / "m_p13_1.json").write_text(
        json.dumps({"id": "m_p13_1", "text": "先派任务A", "received": 1797417400.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    pushed_p13 = []
    monkeypatch.setattr(alwayson, "_push_wechat", pushed_p13.append)
    p13_jobs = []
    def fake_ctl_p13(*a, **kw):
        p13_jobs.append((a, kw.get("prompt", "")))
        # 首工具派工完成后，在发回执前投递一条插话，触发 Layer 2B pre_send drain 并遭遇 os.replace 失败
        (queue / "pending" / "m_p13_2.json").write_text(
            json.dumps({"id": "m_p13_2", "text": "顺便汇报下进度", "received": 1797417405.0}, ensure_ascii=False),
            encoding="utf-8",
        )
        return {"ok": True, "job": f"20261216-18500{len(p13_jobs)}-p13"}

    monkeypatch.setattr(core_mod, "ctl", fake_ctl_p13)
    orig_replace = os.replace
    p13_step = [0]

    def fail_interject_replace(src, dst):
        if str(src).endswith(".interject.tmp"):
            raise OSError("simulated disk full on interject")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_interject_replace)

    def fake_agy_p13(cmd, **kw):
        if not cmd or "agy-task" not in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        p13_step[0] += 1
        if p13_step[0] == 1:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "model": "gemini-4-neon-medium",
                    "data": {
                        "mode": "act", "reply": "已安排任务A", "need_followup": False,
                        "actions": [{"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "任务A"})}],
                    },
                }, ensure_ascii=False), stderr="",
            )
        return subprocess.CompletedProcess(
            cmd, 0,
            stdout=json.dumps({
                "ok": True, "model": "gemini-4-neon-medium",
                "data": {"mode": "reply", "reply": "这是第二条独立回复：任务A已启动", "need_followup": False, "actions": []},
            }, ensure_ascii=False), stderr="",
        )

    monkeypatch.setattr(alwayson.subprocess, "run", fake_agy_p13)
    core_mod.run_wechat_queue(c)
    monkeypatch.setattr(os, "replace", orig_replace)
    monkeypatch.setattr(core_mod, "lock", orig_lock)
    monkeypatch.setattr(core_mod, "_save_consumed_pending_files", orig_save_ledger)

    assert save_lock_states and all(save_lock_states), f"账本保存存在锁外调用: {save_lock_states}"
    assert len(p13_jobs) == 1 and p13_jobs[0][1] == "任务A"
    assert len(pushed_p13) == 2
    assert "已经执行了一部分动作" in pushed_p13[0] and "留在队列里" in pushed_p13[0] and "重复发" in pushed_p13[0]
    assert "第二条独立回复" in pushed_p13[1]


def test_wechat_eio_legacy_collision_proactive_dedup_and_long_audit(tmp_path, monkeypatch):
    """覆盖 Codex Run 5 全部 4 项 P0 与 3 项 P1：
    - P0-1: 旧版无指纹残留（processing & done）首次 EIO 恢复可读后仍不重放；
    - P0-2: 旧版元数据禁止子串/跨分片混配，不误删同名新指令；
    - P0-3: 新消息首次读取 EIO 保留原文不丢、不返回 HELP，恢复后正常处理；
    - P0-4: 未投递成功的 processing 与同名新 pending 跨多轮失败后均完整保留并逐一送达；
    - P1-1: 旧版批次补签在 sent=='ok' 与投递重试两条路径均实际落盘到 done.merged_sigs；
    - P1-2: 多片同文 ["好", "好"] 末片未写日志时，普通 assistant 回复阻断去重不误删上轮 "好"；
    - P1-3: >7500 字符 read_file 后接 assign 遇真实 SQLite 写锁 + 打断，审计仍完整保留 job_id。
    """
    import hashlib
    import sqlite3
    import subprocess
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import alwayson
    import router_core as core_mod
    import session_history as sh

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    queue = tmp_path / "wechat_r5"
    for sub in ("pending", "processing", "done"):
        (queue / sub).mkdir(parents=True)
    monkeypatch.setattr(core_mod, "STATE", state_dir)
    monkeypatch.setattr(core_mod, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core_mod, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setattr(core_mod, "ROOT", tmp_path)
    monkeypatch.setattr(core_mod, "BOARD", tmp_path / "board")
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r\n", encoding="utf-8")
    instr = tmp_path / "instructions.md"
    instr.write_text("指令\n", encoding="utf-8")
    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    (conf_dir / "model.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9/v1/messages", "token": "tok", "model": "claude-test"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core_mod, "PERSONA", persona)
    monkeypatch.setattr(core_mod, "INSTRUCTIONS", instr)
    monkeypatch.setattr(core_mod, "CONF", conf_dir)
    monkeypatch.setattr(core_mod, "workers", lambda: ["ml-train"])
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(alwayson, "live_state", lambda *_a, **_kw: "live-snap")
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: None)
    monkeypatch.setattr(core_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(alwayson.time, "sleep", lambda _s: None)
    c = core_mod.db()

    # --- P0-1: 旧版无指纹残留（processing 与 done 两条路径）首次读取 EIO -> 恢复可读后仍 0 重放 ---
    handled = []
    orig_handle = core_mod.handle
    monkeypatch.setattr(core_mod, "handle", lambda conn, sid, txt, orig: (handled.append(txt), f"reply:{txt}")[1])
    orig_read_bytes = Path.read_bytes
    eio_budget = {"leg_proc.json": 2, "leg_done.json": 1}

    def flaky_read_bytes(self):
        if self.parent.name == "pending" and eio_budget.get(self.name, 0) > 0:
            eio_budget[self.name] -= 1
            raise OSError(5, "Input/output error")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_read_bytes)
    (queue / "processing" / "leg_proc.json").write_text(
        json.dumps({
            "id": "leg_proc", "merged_ids": ["leg_proc", "leg_proc2"],
            "merged_files": ["leg_proc.json", "leg_proc2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797420000.0, "last_received": 1797420005.0,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "leg_proc.json").write_text(
        json.dumps({"id": "leg_proc", "text": "安排A", "received": 1797420000.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "done" / "leg_done.json").write_text(
        json.dumps({
            "id": "leg_done", "merged_ids": ["leg_done", "leg_done2"],
            "merged_files": ["leg_done.json", "leg_done2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797420010.0, "last_received": 1797420015.0, "sent": "ok", "reply": "已取消",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "leg_done.json").write_text(
        json.dumps({"id": "leg_done", "text": "安排A", "received": 1797420010.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "leg_proc.json").exists()
    assert not (queue / "pending" / "leg_done.json").exists()
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)

    # --- P0-2: 旧版元数据禁止子串/跨分片混配，同名新指令绝不被误删 ---
    handled.clear()
    # 子串冲突：旧批次 ["取消安排A", "等通知"] vs 新 pending 正文 "安排A"
    (queue / "processing" / "sub1.json").write_text(
        json.dumps({
            "id": "sub1", "merged_ids": ["sub1", "sub2"],
            "merged_files": ["sub1.json", "sub2.json"], "merged_count": 2,
            "raw_texts": ["取消安排A", "等通知"], "text": "取消安排A\n\n等通知",
            "received": 1797420100.0, "last_received": 1797420105.0,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "sub1.json").write_text(
        json.dumps({"id": "sub1", "text": "安排A", "received": 1797420100.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    # 跨分片错位：旧批次 ["安排A", "取消安排A"]，新 pending 第一片改为 "取消安排A"
    (queue / "processing" / "slot1.json").write_text(
        json.dumps({
            "id": "slot1", "merged_ids": ["slot1", "slot2"],
            "merged_files": ["slot1.json", "slot2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797420200.0, "last_received": 1797420205.0,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "slot1.json").write_text(
        json.dumps({"id": "slot1", "text": "取消安排A", "received": 1797420200.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    core_mod.run_wechat_queue(c)
    flat_parts = [p for batch in handled for p in batch.split("\n\n")]
    assert sorted(flat_parts) == ["取消安排A", "安排A"]

    # --- P0-3: 新消息首次读取 EIO 保留源文件不丢，恢复后正常处理 ---
    handled.clear()
    (queue / "pending" / "new_b.json").write_text(
        json.dumps({"id": "new_b", "text": "请处理B", "received": 1797420300.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    eio_new_b = [1]

    def flaky_new_b(self):
        if self.name == "new_b.json" and self.parent.name == "pending" and eio_new_b[0] > 0:
            eio_new_b[0] -= 1
            raise OSError(5, "transient EIO")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_new_b)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert (queue / "pending" / "new_b.json").exists()
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    core_mod.run_wechat_queue(c)
    assert handled == ["请处理B"]

    # --- P0-4: 同名新消息不覆盖未投递成功的旧 processing 回复（两轮断网 + 第三轮恢复） ---
    handled.clear()
    old_sig = hashlib.sha256(b'{"id":"dup1","text":"old-msg"}').hexdigest()
    (queue / "processing" / "dup1.json").write_text(
        json.dumps({
            "id": "dup1", "text": "旧消息", "status": "ok", "reply": "旧消息的回复",
            "sent": "failed: net1", "merged_files": ["dup1.json"], "merged_sigs": {"dup1.json": old_sig},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "dup1.json").write_text(
        json.dumps({"id": "dup1", "text": "新消息", "received": 1797420400.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    pushed_p04 = []
    net_ok = [False]

    def flaky_push(msg):
        if not net_ok[0]:
            raise RuntimeError("network down")
        pushed_p04.append(msg)

    monkeypatch.setattr(alwayson, "_push_wechat", flaky_push)
    core_mod.run_wechat_queue(c)
    # 断网期间两份未送达回复都必须完整留在 processing/
    assert len(list((queue / "processing").glob("dup1*.json"))) == 2
    assert pushed_p04 == []
    net_ok[0] = True
    core_mod.run_wechat_queue(c)
    assert pushed_p04 == ["旧消息的回复", "reply:新消息"]
    assert list((queue / "processing").glob("dup1*.json")) == []
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: None)

    # --- P1-1: 旧版批次补签在 sent=='ok' 与投递重试路径均实际写入 done.merged_sigs ---
    orig_unlink = Path.unlink
    raw_s1 = json.dumps({"id": "legs1", "text": "旧任务1", "received": 1797420500.0}, ensure_ascii=False)
    raw_s2 = json.dumps({"id": "legs2", "text": "旧任务2", "received": 1797420510.0}, ensure_ascii=False)
    sha_s1 = hashlib.sha256(raw_s1.encode("utf-8")).hexdigest()
    sha_s2 = hashlib.sha256(raw_s2.encode("utf-8")).hexdigest()
    (queue / "pending" / "legs1.json").write_text(raw_s1, encoding="utf-8")
    (queue / "pending" / "legs2.json").write_text(raw_s2, encoding="utf-8")
    (queue / "processing" / "legs1.json").write_text(
        json.dumps({
            "id": "legs1", "merged_files": ["legs1.json"], "merged_ids": ["legs1"], "merged_count": 1,
            "raw_texts": ["旧任务1"], "text": "旧任务1", "received": 1797420500.0,
            "sent": "ok", "reply": "已完成1", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "processing" / "legs2.json").write_text(
        json.dumps({
            "id": "legs2", "merged_files": ["legs2.json"], "merged_ids": ["legs2"], "merged_count": 1,
            "raw_texts": ["旧任务2"], "text": "旧任务2", "received": 1797420510.0,
            "sent": "failed: timeout", "reply": "已完成2", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("deny"))
        if self.parent.name == "pending" and self.name in ("legs1.json", "legs2.json")
        else orig_unlink(self, *a, **kw),
    )
    core_mod.run_wechat_queue(c)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    done_s1 = json.loads(next((queue / "done").glob("legs1*.json")).read_text(encoding="utf-8"))
    done_s2 = json.loads(next((queue / "done").glob("legs2*.json")).read_text(encoding="utf-8"))
    assert done_s1.get("merged_sigs", {}).get("legs1.json") == sha_s1
    assert done_s2.get("merged_sigs", {}).get("legs2.json") == sha_s2
    for fn in ("legs1.json", "legs2.json"):
        if (queue / "pending" / fn).exists():
            (queue / "pending" / fn).unlink()

    # --- P1-2: 连续两片同文 ["好", "好"] 末片未落微信日志时，普通回复阻断去重不误删上一轮 "好" ---
    monkeypatch.setattr(core_mod, "handle", orig_handle)
    monkeypatch.setenv("ROUTER_BACKEND", "claude")
    t0 = 1797421000.0
    iso_t0 = datetime.fromtimestamp(t0, tz=ZoneInfo("UTC")).isoformat()
    iso_t0_r = datetime.fromtimestamp(t0 + 2, tz=ZoneInfo("UTC")).isoformat()
    iso_t1 = datetime.fromtimestamp(t0 + 80, tz=ZoneInfo("UTC")).isoformat()
    monkeypatch.setattr(sh, "recent_wechat", lambda: [
        {"role": "user", "content": "好", "_ts": iso_t0},
        {"role": "assistant", "content": "上一轮回答", "_ts": iso_t0_r},
        {"role": "user", "content": "好", "_ts": iso_t1},
    ])
    (queue / "pending" / "same1.json").write_text(
        json.dumps({"id": "same1", "text": "好", "received": t0 + 80}, ensure_ascii=False), encoding="utf-8"
    )
    (queue / "pending" / "same2.json").write_text(
        json.dumps({"id": "same2", "text": "好", "received": t0 + 81}, ensure_ascii=False), encoding="utf-8"
    )
    cap_same = {}
    monkeypatch.setattr(
        sh,
        "model_request",
        lambda cfg, h, body, **kw: (cap_same.setdefault("messages", body["messages"]), {"content": [{"type": "text", "text": "收到"}], "stop_reason": "end_turn"})[1],
    )
    core_mod.run_wechat_queue(c)
    assert len(cap_same["messages"]) == 3
    assert cap_same["messages"][0]["role"] == "user" and cap_same["messages"][0]["content"].endswith("好")
    assert cap_same["messages"][1] == {"role": "assistant", "content": "上一轮回答"}
    assert cap_same["messages"][2] == {"role": "user", "content": "好\n\n好"}

    # --- P1-3: >7500 字符 read_file 真实读取成功后接 assign 遇真实 SQLite 写锁 + 打断，审计裁剪读结果并保留独立 job_ids ---
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")
    monkeypatch.setattr(sh, "recent_wechat", list)
    monkeypatch.setattr(core_mod, "READ_ROOT", tmp_path.resolve())
    big_file = tmp_path / "big_log.txt"
    big_file.write_text("\n".join(f"line-{i:04d}-" + ("X" * 120) for i in range(80)), encoding="utf-8")
    c.execute("PRAGMA busy_timeout = 50")
    c_lock = sqlite3.connect(state_dir / "router.sqlite", timeout=0.05)
    c_lock.isolation_level = None
    hist_long = []
    monkeypatch.setattr(sh, "append", lambda sid, title, rows, **kw: hist_long.extend(rows))
    monkeypatch.setattr(sh, "label_auto", lambda *_a, **_kw: None)
    (queue / "pending" / "long_aud.json").write_text(
        json.dumps({"id": "long_aud", "text": "先看大文件再派两项活", "received": 1797422000.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    ctl_long = []

    def fake_ctl_long(*a, **kw):
        ctl_long.append((a, kw.get("prompt", "")))
        c_lock.execute("BEGIN IMMEDIATE")
        core_mod._touch_wechat_signal(".force-interrupt", "force-long-audit")
        return {"ok": True, "job": "20261216-191500-long99"}

    monkeypatch.setattr(core_mod, "ctl", fake_ctl_long)
    monkeypatch.setattr(
        alwayson.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0,
            stdout=json.dumps({
                "ok": True, "model": "gemini-4-neon-medium",
                "data": {
                    "mode": "act", "reply": "", "need_followup": True,
                    "actions": [
                        {"tool": "read_file", "args_json": json.dumps({"path": str(big_file)})},
                        {"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "大文件后第一项派工"})},
                        {"tool": "assign", "args_json": json.dumps({"worker": "ml-train", "task": "不应执行的第二项派工"})},
                    ],
                },
            }, ensure_ascii=False), stderr="",
        ),
    )
    try:
        core_mod.run_wechat_queue(c)
    finally:
        if c_lock.in_transaction:
            c_lock.execute("ROLLBACK")
        c_lock.close()
    assert len(ctl_long) == 1 and ctl_long[0][1] == "大文件后第一项派工"
    action_rows = [
        r for r in hist_long
        if isinstance(r, dict) and "[hop0 actions] " in str(r.get("message", {}).get("content", ""))
    ]
    assert len(action_rows) == 1
    raw_content = action_rows[0]["message"]["content"]
    audit_list = json.loads(raw_content.split("[hop0 actions] ", 1)[1])
    assert audit_list[0]["tool"] == "read_file" and audit_list[0]["ok"] is True
    assert audit_list[0]["result"].endswith("…") and len(audit_list[0]["result"]) <= 605
    assert "line-0000-" in audit_list[0]["result"]
    assert audit_list[1]["tool"] == "assign" and audit_list[1]["ok"] is False
    assert audit_list[1]["job_ids"] == ["20261216-191500-long99"]
    c.close()


def test_wechat_partial_backfill_done_expiry_record_eio_and_midround_fifo(tmp_path, monkeypatch):
    """覆盖 Codex Run 6 全部 2 项 P0 与 1 项 P1：
    - P0-1a: 旧批次部分补签（第一片持续 EIO、第二片 unlink 失败写进 done.merged_sigs）跨 runner 恢复后第一片仍不重放；
    - P0-1b: 超过 7 天的 done 归档在关联残留 pending 仍存在（含瞬时 EIO）时不得被过期删除；
    - P0-2a: done 记录自身发生 EIO 时 fail-closed 暂停领取新消息，不重放已取消指令；
    - P0-2b: processing 记录自身发生 EIO 时保留原文件不覆盖空中断提示，恢复后正常投递原回复；
    - P1-1: 同轮内旧回复重试失败后网络恢复，新回复落盘暂缓投递，下轮严格按 A -> B 顺序送达。
    """
    import alwayson
    import router_core as core_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    queue = tmp_path / "wechat_r6"
    for sub in ("pending", "processing", "done"):
        (queue / sub).mkdir(parents=True)
    monkeypatch.setattr(core_mod, "STATE", state_dir)
    monkeypatch.setattr(core_mod, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core_mod, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: None)
    c = core_mod.db()

    handled = []
    monkeypatch.setattr(core_mod, "handle", lambda conn, sid, txt, orig: (handled.append(txt), f"reply:{txt}")[1])
    orig_read_bytes = Path.read_bytes
    orig_read_text = Path.read_text
    orig_unlink = Path.unlink

    # --- P0-1a: 部分补签旧批次（p1 持续 EIO，p2 unlink 失败写入 done.merged_sigs）-> 下一轮故障全清仍 0 重放 ---
    (queue / "processing" / "pb1.json").write_text(
        json.dumps({
            "id": "pb1", "merged_ids": ["pb1", "pb2"],
            "merged_files": ["pb1.json", "pb2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797430000.0, "last_received": 1797430005.0,
            "sent": "ok", "reply": "已取消A", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "pb1.json").write_text(
        json.dumps({"id": "pb1", "text": "安排A", "received": 1797430000.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "pb2.json").write_text(
        json.dumps({"id": "pb2", "text": "取消安排A", "received": 1797430005.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda self: (_ for _ in ()).throw(OSError(5, "EIO pb1"))
        if self.parent.name == "pending" and self.name == "pb1.json"
        else orig_read_bytes(self),
    )
    monkeypatch.setattr(
        Path, "unlink",
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("deny pb2"))
        if self.parent.name == "pending" and self.name == "pb2.json"
        else orig_unlink(self, *a, **kw),
    )
    core_mod.run_wechat_queue(c)
    assert handled == []
    done_pb = json.loads(next((queue / "done").glob("pb1*.json")).read_text(encoding="utf-8"))
    assert "pb2.json" in (done_pb.get("merged_sigs") or {}) and "pb1.json" not in (done_pb.get("merged_sigs") or {})
    # 下一轮两项故障全部解除：pb1 与 pb2 均被识别为旧批次残留清理，绝不进入 handle("安排A")
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "pb1.json").exists()
    assert not (queue / "pending" / "pb2.json").exists()

    # --- P0-1b: >7 天旧 done 归档在关联 pending 残留（含瞬时 EIO）时不得过期删除 ---
    old_done = queue / "done" / "old7d.json"
    old_done.write_text(
        json.dumps({
            "id": "old7d", "merged_ids": ["old7d"], "merged_files": ["old7d.json"], "merged_count": 1,
            "raw_texts": ["老任务A"], "text": "老任务A", "received": 1797430100.0,
            "sent": "ok", "reply": "老回复", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    old_mtime = time.time() - 10 * 86400
    os.utime(old_done, (old_mtime, old_mtime))
    (queue / "pending" / "old7d.json").write_text(
        json.dumps({"id": "old7d", "text": "老任务A", "received": 1797430100.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda self: (_ for _ in ()).throw(OSError(5, "EIO old7d"))
        if self.parent.name == "pending" and self.name == "old7d.json"
        else orig_read_bytes(self),
    )
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert old_done.exists()  # 残留 pending 未核验完成前，超过 7 天的 done 证据必须保留
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "old7d.json").exists()
    assert not old_done.exists()  # 残留彻底清除后才允许过期回收

    # --- P0-2a: done 记录自身 EIO 时 fail-closed 不消费残留 pending；恢复后清理不重放 ---
    ev_done = queue / "done" / "ev1.json"
    ev_done.write_text(
        json.dumps({
            "id": "ev1", "merged_ids": ["ev1"], "merged_files": ["ev1.json"], "merged_count": 1,
            "raw_texts": ["安排A"], "text": "安排A", "received": 1797430200.0,
            "sent": "ok", "reply": "已取消", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "ev1.json").write_text(
        json.dumps({"id": "ev1", "text": "安排A", "received": 1797430200.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **kw: (_ for _ in ()).throw(OSError(5, "EIO done ev1"))
        if self.parent.name == "done" and self.name == "ev1.json"
        else orig_read_text(self, *a, **kw),
    )
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert (queue / "pending" / "ev1.json").exists()
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "ev1.json").exists()

    # --- P0-2b: processing 自身 EIO 时绝不用空对象覆盖原回复，恢复后正常投递原回复 ---
    undeliv = queue / "processing" / "keep1.json"
    undeliv.write_text(
        json.dumps({
            "id": "keep1", "text": "旧请求", "status": "ok", "reply": "重要旧回复",
            "sent": "failed: net", "merged_files": ["keep1.json"],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    pushed_eio = []
    monkeypatch.setattr(alwayson, "_push_wechat", pushed_eio.append)
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **kw: (_ for _ in ()).throw(OSError(5, "EIO proc keep1"))
        if self.parent.name == "processing" and self.name == "keep1.json"
        else orig_read_text(self, *a, **kw),
    )
    core_mod.run_wechat_queue(c)
    assert pushed_eio == []
    assert undeliv.exists()
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    core_mod.run_wechat_queue(c)
    assert pushed_eio == ["重要旧回复"]
    assert not undeliv.exists()

    # --- P1-1: 同轮旧回复 A 投递失败后网络中途恢复，B 落盘暂缓发，下轮严格按 A -> B 送达 ---
    handled.clear()
    (queue / "processing" / "fifo1.json").write_text(
        json.dumps({
            "id": "fifo1", "text": "消息A", "status": "ok", "reply": "A旧回复",
            "sent": "failed: net1", "merged_files": ["fifo1.json"],
            "merged_sigs": {"fifo1.json": "0" * 64},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "fifo1.json").write_text(
        json.dumps({"id": "fifo1", "text": "消息B", "received": 1797430300.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    pushed_fifo = []
    push_attempts = [0]

    def fail_first_then_recover(msg):
        push_attempts[0] += 1
        if push_attempts[0] == 1:
            # 模拟 A 重试失败，此后同一轮内网络立刻恢复
            raise RuntimeError("net2 temporary")
        pushed_fifo.append(msg)

    monkeypatch.setattr(alwayson, "_push_wechat", fail_first_then_recover)
    core_mod.run_wechat_queue(c)
    # 即使网络在 B 生成前已恢复，本轮也不得越过 A 先发 B
    assert pushed_fifo == []
    assert handled == ["消息B"]
    assert len(list((queue / "processing").glob("fifo1*.json"))) == 2
    # 下一轮按 FIFO 顺序先发 A 再发 B
    core_mod.run_wechat_queue(c)
    assert pushed_fifo == ["A旧回复", "reply:消息B"]
    c.close()


def test_wechat_multi_evidence_scandir_stat_eio_and_triple_fifo(tmp_path, monkeypatch):
    """覆盖 Codex Run 7 全部 2 项 P0 与 2 项 P1：
    - P0-1: 同名已签名旧归档与部分补签旧批次并存 + 首轮 EIO -> 次轮恢复后按全部候选证据拦截，0 重放；
    - P0-2: done 目录 os.scandir 报 PermissionError 时 fail-closed 阻断领取，不重放已取消指令；
    - P1-1: 同名 A/B/C 三条消息跨两轮断网并发生文件名复用，仍严格按 A -> B -> C 送达且各处理一次；
    - P1-2: 多片领取 unlink 失败后 stat 抛 EIO 或账本落盘失败，不中断已领取批次进入 handle()。
    """
    import alwayson
    import router_core as core_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    queue = tmp_path / "wechat_r7"
    for sub in ("pending", "processing", "done"):
        (queue / sub).mkdir(parents=True)
    monkeypatch.setattr(core_mod, "STATE", state_dir)
    monkeypatch.setattr(core_mod, "WECHAT_QUEUE", queue)
    monkeypatch.setattr(core_mod, "wechat_log", lambda *a, **kw: None)
    monkeypatch.setenv("ROUTER_WECHAT_NO_DEBOUNCE", "1")
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: None)
    c = core_mod.db()

    handled = []
    orig_handle = core_mod.handle
    monkeypatch.setattr(core_mod, "handle", lambda conn, sid, txt, orig: (handled.append(txt), f"reply:{txt}")[1])
    orig_read_bytes = Path.read_bytes
    orig_unlink = Path.unlink
    orig_scandir = os.scandir
    orig_stat = os.stat

    # --- P0-1: 同名已签名旧 done + 部分补签旧批次 + 首轮 EIO -> 次轮恢复 0 重放 ---
    (queue / "done" / "pb1_ancient.json").write_text(
        json.dumps({
            "id": "pb1_ancient", "merged_files": ["pb1.json"],
            "merged_sigs": {"pb1.json": "a" * 64}, "sent": "ok", "reply": "远古旧归档", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "processing" / "pb1.json").write_text(
        json.dumps({
            "id": "pb1", "merged_ids": ["pb1", "pb2"],
            "merged_files": ["pb1.json", "pb2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797440000.0, "last_received": 1797440005.0,
            "sent": "ok", "reply": "已取消A", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "pb1.json").write_text(
        json.dumps({"id": "pb1", "text": "安排A", "received": 1797440000.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "pb2.json").write_text(
        json.dumps({"id": "pb2", "text": "取消安排A", "received": 1797440005.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda self: (_ for _ in ()).throw(OSError(5, "EIO pb1"))
        if self.parent.name == "pending" and self.name == "pb1.json"
        else orig_read_bytes(self),
    )
    monkeypatch.setattr(
        Path, "unlink",
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("deny pb2"))
        if self.parent.name == "pending" and self.name == "pb2.json"
        else orig_unlink(self, *a, **kw),
    )
    core_mod.run_wechat_queue(c)
    assert handled == []
    # 次轮恢复：即使远古旧 SHA 不匹配当前 pb1.json，也不能覆盖同批次的未签名旧版元数据证据
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "pb1.json").exists()
    assert not (queue / "pending" / "pb2.json").exists()

    # --- P0-2: done 目录 os.scandir 报 PermissionError -> fail-closed 不重放 ---
    (queue / "done" / "sc1.json").write_text(
        json.dumps({
            "id": "sc1", "merged_ids": ["sc1", "sc2"],
            "merged_files": ["sc1.json", "sc2.json"], "merged_count": 2,
            "raw_texts": ["安排A", "取消安排A"], "text": "安排A\n\n取消安排A",
            "received": 1797440100.0, "last_received": 1797440105.0,
            "sent": "ok", "reply": "已取消", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "sc1.json").write_text(
        json.dumps({"id": "sc1", "text": "安排A", "received": 1797440100.0}, ensure_ascii=False),
        encoding="utf-8",
    )

    def block_done_scandir(path="."):
        if Path(path).resolve() == (queue / "done").resolve():
            raise PermissionError(13, "Permission denied", str(path))
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", block_done_scandir)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert (queue / "pending" / "sc1.json").exists()
    monkeypatch.setattr(os, "scandir", orig_scandir)
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "sc1.json").exists()

    # --- P1-2: 多片领取 unlink 失败后 stat 抛 EIO 不中断当前批次进入 handle() ---
    handled.clear()
    (queue / "pending" / "st1.json").write_text(
        json.dumps({"id": "st1", "text": "分片一", "received": 1797440200.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "st2.json").write_text(
        json.dumps({"id": "st2", "text": "分片二", "received": 1797440201.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    unlink_hit = [False]

    def deny_st1_unlink(self, *a, **kw):
        if self.parent.name == "pending" and self.name == "st1.json":
            unlink_hit[0] = True
            raise PermissionError("deny st1")
        return orig_unlink(self, *a, **kw)

    def eio_st1_stat(path, *a, **kw):
        if unlink_hit[0] and Path(path).name == "st1.json" and Path(path).parent.name == "pending":
            raise OSError(5, "EIO stat st1")
        return orig_stat(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", deny_st1_unlink)
    monkeypatch.setattr(os, "stat", eio_st1_stat)
    core_mod.run_wechat_queue(c)
    assert handled == ["分片一\n\n分片二"]
    monkeypatch.setattr(os, "stat", orig_stat)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    # 下一轮清理残留且不重放
    handled.clear()
    core_mod.run_wechat_queue(c)
    assert handled == []
    assert not (queue / "pending" / "st1.json").exists()

    # --- P1-1: 同名 A/B/C 三条消息跨两轮断网并复用原文件名，严格按 A -> B -> C 送达 ---
    handled.clear()
    (queue / "processing" / "m3.json").write_text(
        json.dumps({
            "id": "m3", "text": "消息A", "status": "ok", "reply": "A旧回复",
            "sent": "failed: net1", "merged_files": ["m3.json"],
            "merged_sigs": {"m3.json": "b" * 64},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "m3.json").write_text(
        json.dumps({"id": "m3", "text": "消息B", "received": 1797440300.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    pushed_abc = []
    # Run 1: A 重试失败 -> B 生成后暂缓投递（落盘为带后缀文件名，claim_seq=1）
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _m: (_ for _ in ()).throw(RuntimeError("net down r1")))
    core_mod.run_wechat_queue(c)
    assert handled == ["消息B"]
    assert pushed_abc == []

    # Run 2: C 复用同名 pending/m3.json 到达；A 重试成功并释放 processing/m3.json，B 重试失败，C 复用 processing/m3.json 暂缓投递（claim_seq=2）
    (queue / "pending" / "m3.json").write_text(
        json.dumps({"id": "m3", "text": "消息C", "received": 1797440400.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    r2_calls = [0]

    def push_r2(msg):
        r2_calls[0] += 1
        if r2_calls[0] == 1:
            pushed_abc.append(msg)  # A 送达
            return
        raise RuntimeError("net down on B")  # B 失败

    monkeypatch.setattr(alwayson, "_push_wechat", push_r2)
    core_mod.run_wechat_queue(c)
    assert handled == ["消息B", "消息C"]
    assert pushed_abc == ["A旧回复"]
    assert (queue / "processing" / "m3.json").exists()  # C 确实复用了原文件名 m3.json

    # Run 3: 网络全恢复 -> 必须按单调 claim_seq 严格先 B 后 C 送达，且绝不重复处理
    monkeypatch.setattr(alwayson, "_push_wechat", pushed_abc.append)
    core_mod.run_wechat_queue(c)
    assert handled == ["消息B", "消息C"]
    assert pushed_abc == ["A旧回复", "reply:消息B", "reply:消息C"]

    # --- Run 8 P1-1: 单片领取后 handle() 期间 SystemExit 崩溃，磁盘已有 claim_seq，重启严格先 A 后 B ---
    (queue / "processing" / "crash_a.json").write_text(
        json.dumps({
            "id": "crash_a", "claim_seq": 100, "text": "消息A", "status": "ok", "reply": "A未发回复",
            "sent": "failed: net", "merged_files": ["crash_a.json"],
            "merged_sigs": {"crash_a.json": "c" * 64},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "0000_crash_b.json").write_text(
        json.dumps({"id": "0000_crash_b", "text": "单条B", "received": 1797440500.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _m: (_ for _ in ()).throw(RuntimeError("net down crash")))

    def crash_on_b(conn, sid, txt, orig):
        raise SystemExit(99)

    monkeypatch.setattr(core_mod, "handle", crash_on_b)
    with pytest.raises(SystemExit):
        core_mod.run_wechat_queue(c)
    b_disk = json.loads((queue / "processing" / "0000_crash_b.json").read_text(encoding="utf-8"))
    assert isinstance(b_disk.get("claim_seq"), int) and b_disk["claim_seq"] > 100
    assert "0000_crash_b.json" in (b_disk.get("merged_sigs") or {})
    pushed_crash = []
    monkeypatch.setattr(alwayson, "_push_wechat", pushed_crash.append)
    core_mod.run_wechat_queue(c)
    assert len(pushed_crash) == 2
    assert pushed_crash[0] == "A未发回复"
    assert "单条B" in pushed_crash[1] and "打断" in pushed_crash[1]

    # --- Run 8 P1-2: 同名历史归档 + 队首 /小3 读取 EIO 时，后续普通正文绝不越过进入小r ask() ---
    monkeypatch.setattr(core_mod, "handle", orig_handle)
    ask_calls = []
    xiao3_calls = []
    monkeypatch.setattr(core_mod, "ask", lambda conn, sid, txt, orig, **kw: (ask_calls.append(txt), "router-ans")[1])
    monkeypatch.setattr(core_mod, "xiao3_chat", lambda txt: (xiao3_calls.append(txt), "xiao3-ans")[1])
    (queue / "done" / "old_ctrl.json").write_text(
        json.dumps({
            "id": "old_ctrl", "merged_files": ["0001_ctrl.json"],
            "merged_sigs": {"0001_ctrl.json": "d" * 64}, "sent": "ok", "reply": "旧归档", "status": "ok",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "0001_ctrl.json").write_text(
        json.dumps({"id": "0001_ctrl", "text": "/小3", "received": 1797440600.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (queue / "pending" / "0002_body.json").write_text(
        json.dumps({"id": "0002_body", "text": "帮我查一下", "received": 1797440601.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda self: (_ for _ in ()).throw(OSError(5, "EIO ctrl"))
        if self.parent.name == "pending" and self.name == "0001_ctrl.json"
        else orig_read_bytes(self),
    )
    core_mod.run_wechat_queue(c)
    # 队首 /小3 不可读：后续正文绝不得提前进入小r ask()
    assert ask_calls == []
    assert xiao3_calls == []
    assert (queue / "pending" / "0001_ctrl.json").exists()
    assert (queue / "pending" / "0002_body.json").exists()
    # 恢复可读后：先执行 /小3 切换目标，再且仅调用一次 xiao3_chat()
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    core_mod.run_wechat_queue(c)
    assert ask_calls == []
    assert xiao3_calls == ["帮我查一下"]
    c.close()


def test_patrol_backup_world_state_and_broad_auto_remediate(tmp_path, monkeypatch, capsys):
    import patrol

    # 1) _check_backups detects failed + stale backups, ignores missing status file
    missing_cfg = {"patrol": {"checks": {"backup_status_path": str(tmp_path / "nope.json")}}}
    assert patrol._check_backups(missing_cfg) == []

    now = time.time()
    status_p = tmp_path / "backup_status.json"
    status_p.write_text(
        json.dumps({
            "ecs_pull": {"ok": False, "msg": "rsync failed", "ts": now - 3600},
            "bwg_pull": {"ok": True, "msg": "sha256=ok", "ts": now - 1800},
            "snap_ssd": {"ok": False, "msg": "rsync failed rc=23", "ts": now - 1800},
            "snap_nas": {"ok": True, "msg": "plain ok", "ts": now - 36.4 * 3600},
            "nas_mirror": {"ok": True, "msg": "MIRROR_OK", "ts": now - 4 * 3600},
        }),
        encoding="utf-8",
    )
    bk_cfg = {"patrol": {"checks": {"backup_status_path": str(status_p), "backup_max_age_hours": 30}}}
    bk_alerts = patrol._check_backups(bk_cfg)
    assert {(a["name"], a["state"]) for a in bk_alerts} == {
        ("ecs_pull", "failed"),
        ("snap_ssd", "failed"),
        ("snap_nas", "stale"),
    }

    # 2) _check_world_state_freshness detects stale LIVE-STATE.json
    board = tmp_path / "board"
    board.mkdir()
    ls_p = board / "LIVE-STATE.json"
    # Use a valid snapshot so this checks freshness, independent of empty-state rejection.
    ls_p.write_text(json.dumps({"infra": {"mem_sync": {"state": "synced"}}}), encoding="utf-8")
    old_ts = now - 25 * 60
    os.utime(ls_p, (old_ts, old_ts))
    ws_cfg = {"paths": {"board_dir": str(board)}, "patrol": {"checks": {"world_state_max_age_minutes": 15}}}
    ws_issue = patrol._check_world_state_freshness(ws_cfg)
    assert ws_issue is not None and ws_issue["service"] == "world-state-snapshot" and "stale(" in ws_issue["state"]
    os.utime(ls_p, (now, now))
    assert patrol._check_world_state_freshness(ws_cfg) is None

    # 3) _alert_signature normalizes dynamic durations/ages so cooldown stays stable
    sig1 = patrol._alert_signature(["backup:snap_nas:stale:36.4h", "service:world-state-snapshot:stale(25m)"], [])
    sig2 = patrol._alert_signature(["backup:snap_nas:stale:37.1h", "service:world-state-snapshot:stale(45m)"], [])
    assert sig1 == sig2

    # 4) _remediable_issues covers backups, non-conflict mem_sync, active inbox, disks, failures
    rem = patrol._remediable_issues({
        "backup_alerts": bk_alerts,
        "mem_sync": {"enabled": True, "conflicts": [], "state": "error"},
        "stale_inbox": [
            {"worker": "ml-train", "file": "a.msg", "paused": False},
            {"worker": "hpc-ops", "file": "b.msg", "paused": True},
        ],
        "disk_alerts": [{"mount": "/data", "used_pct": 91.2}],
        "recent_failures": ["ml-train/3_analyze: 失败 2 次"],
        "service_alerts": [{"service": "world-state-snapshot", "state": "stale(25m)"}],
    }, [])
    assert "backup:ecs_pull:failed" in rem
    assert "backup:snap_nas:stale" in rem
    assert "mem_sync:error" in rem
    assert "inbox:ml-train:a.msg" in rem
    assert "inbox:hpc-ops:b.msg" not in rem
    assert "disk:/data" in rem
    assert "service:world-state-snapshot:stale" in rem
    assert any(x.startswith("failures:") for x in rem)
    # Conflicts stay owner-decision, not auto-remediated
    rem_conflict = patrol._remediable_issues({"mem_sync": {"enabled": True, "conflicts": ["a.conflict.md"], "state": "error"}}, [])
    assert not any(x.startswith("mem_sync:") for x in rem_conflict)

    # 5) End-to-end: backup failure triggers agy remediate, and already-deduped decision_issues do NOT swallow auto_remediated
    state_dir = tmp_path / "router/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    persona = tmp_path / "persona.md"
    persona.write_text("我是小r", encoding="utf-8")
    cfg = {
        "paths": {"board_dir": str(board), "logs_dir": str(tmp_path / "logs"), "bin_dir": str(tmp_path / "bin")},
        "channels": {"wechat_enabled": False},
        "patrol": {"enabled": True, "auto_remediate": {"enabled": True, "cooldown_minutes": 30, "max_per_24h": 6}},
    }
    monkeypatch.setattr(patrol, "_state_dir", lambda _cfg: state_dir)
    monkeypatch.setattr(patrol, "_append_board", lambda *a, **kw: None)
    monkeypatch.setattr(patrol, "_append_history", lambda *a, **kw: None)
    monkeypatch.setattr(patrol.xc, "resolve_identity_file", lambda *a, **kw: persona)

    deduped_decision = ["演进告警待查看：2 条"]
    dec_sig = patrol._alert_signature([], deduped_decision)
    # A last_seen timestamp alone does not prove a prior notification.
    notified = {"last_seen": now - 60, "last_notified": now - 60, "notified_tier": "decision"}
    patrol._save_state(cfg, {"last_patrol_ts": 0, "last_alerts": {dec_sig: notified}, "briefings_sent": {}})

    broken = {
        "live_jobs_count": 0, "deadlocks": [], "stalled_live_jobs": [], "agy_lock_jam": None,
        "failed_selftasks": [], "stalled_oneshots": [], "stale_inbox": [], "wechat_fail": None,
        "mem_sync": {"enabled": True, "conflicts": [], "state": "synced"},
        "backup_alerts": [{"name": "ecs_pull", "state": "failed", "age_h": 1.0, "msg": "rsync failed"}],
        "disk_alerts": [], "service_alerts": [], "unread_evolve_alerts": 2,
        "recent_failures": [], "online_autodl": [], "gpu_idle_alerts": [], "heartbeat_stuck": False,
        "high_issues": ["backup:ecs_pull:failed:rsync failed"],
        "decision_issues": deduped_decision,
        "info_notes": [],
    }
    repaired = {**broken, "backup_alerts": [], "high_issues": []}
    calls = {"n": 0}
    monkeypatch.setattr(patrol, "_run_zero_token_checks", lambda _c: (calls.__setitem__("n", calls["n"] + 1) or (broken if calls["n"] == 1 else repaired)))
    prompts = []
    monkeypatch.setattr(
        patrol,
        "_call_agy_remediate",
        lambda _c, prompt, _s, **_kw: (prompts.append(prompt), {
            "resolved": True,
            "root_cause": "/data/backups/ecs 缺少执行位",
            "actions_taken": ["chmod 0700 /data/backups/ecs", "pull-cloud-backups.sh"],
            "notify_owner": False,
            "urgent": False,
            "wechat_text": "",
            "board_line": "已自动修复备份权限并重跑通过",
        })[1],
    )
    # Must NOT hit Tier 3 xiaor-patrol because remaining decision_issues is already deduped
    monkeypatch.setattr(patrol, "_call_agy", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call Tier 3")))
    rc = patrol.run_patrol(cfg, force=False, as_json=True)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tier"] == "auto_remediated" and out["resolved"] is True
    assert len(prompts) == 1 and "ecs_pull" in prompts[0] and "pull-cloud-backups.sh" in prompts[0]


def test_call_agy_remediate_prefers_xiaor_bg_and_fallbacks_to_interactive(tmp_path, monkeypatch):
    import patrol

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_bin = bin_dir / "agy-task"
    agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    ws = tmp_path / "ws"
    # Missing policies force diagnostics-only mode, which cannot claim a repair.
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"tools": ["diagnose"]}), encoding="utf-8")
    cfg = {
        "paths": {"bin_dir": str(bin_dir), "workspace": str(ws), "exec_settings": str(policy)},
        "patrol": {"auto_remediate": {"enabled": True, "model": "gemini-4-neon-medium", "lane": "xiaor-bg"}},
    }
    seen_lanes = []

    valid_report = {
        "resolved": True,
        "root_cause": "transient busy",
        "actions_taken": ["checked status"],
        "notify_owner": False,
        "urgent": False,
        "wechat_text": "",
        "board_line": "recovered",
    }

    def fake_run(cmd, **kw):
        lane = cmd[cmd.index("--lane") + 1]
        seen_lanes.append(lane)
        if lane == "xiaor-bg":
            return SimpleNamespace(returncode=1, stdout=json.dumps({"ok": False, "status": "busy", "error": "lock busy"}), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": valid_report}), stderr="")

    monkeypatch.setattr(patrol.subprocess, "run", fake_run)
    res = patrol._call_agy_remediate(cfg, "fix it", patrol.REMEDIATE_SCHEMA)
    assert res == valid_report
    assert seen_lanes == ["xiaor-bg", "interactive"]


def test_agentctl_running_job_mtime_counts_started_ts(tmp_path, monkeypatch):
    ctl = load_script("control-plane/agentctl")
    jobs = tmp_path / "jobs"
    jid = "20261217-100001-fresh"
    jdir = jobs / jid
    jdir.mkdir(parents=True)
    now = time.time()
    (jdir / "pid").write_text(str(os.getpid()), encoding="utf-8")
    (jdir / "meta.json").write_text(json.dumps({"target": "ml-train", "started": now - 2.0}), encoding="utf-8")
    monkeypatch.setattr(ctl, "JOBS", str(jobs))
    # Even before events.jsonl exists, a live process's started timestamp must prevent false stuck alerts
    mtime = ctl._running_job_mtime("ml-train")
    assert abs(mtime - (now - 2.0)) < 0.05


def test_push_wechat_parses_http_500_body_and_classifies_window_vs_transient(tmp_path, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    import alwayson

    weclaw = tmp_path / "weclaw"
    weclaw.mkdir()
    (weclaw / "router-owner.json").write_text(json.dumps({"User": "u1@im.wechat"}), encoding="utf-8")
    tok = weclaw / "context-tokens.json"
    tok.write_text('{"u":"old"}', encoding="utf-8")
    os.utime(tok, (time.time() - 25 * 3600, time.time() - 25 * 3600))
    cfg = {"paths": {"weclaw_dir": str(weclaw)}, "channels": {"wechat_api": "http://127.0.0.1:18012/api/send"}}
    monkeypatch.setattr(alwayson.xc, "load_config", lambda *a, **kw: cfg)

    def make_http_err(code, payload):
        return urllib.error.HTTPError(
            "http://127.0.0.1:18012/api/send", code, "Internal Server Error", {},
            io.BytesIO(payload.encode("utf-8")),
        )

    # Exact classification table covering all Codex adversarial cases
    cases = [
        (500, "send failed: ilink error -2: context_token expired", False, 100, True),
        (500, '{"ret": -2}', False, 100, True),
        (500, "ret=-14", False, 100, True),
        (429, "ret=-2", False, 30 * 3600, False),
        (503, "context_token expired", False, 30 * 3600, False),
        (500, "send failed: HTTP 503", False, 30 * 3600, False),
        (500, "send failed: quota exceeded", False, 30 * 3600, False),
        (500, "ret=-20", False, 30 * 3600, False),
        (500, "send failed: ret=-20", False, 30 * 3600, False),
        (500, "send failed: rejected ret=-14", False, 100, True),
        (500, "send media failed: expired url", True, 30 * 3600, False),
        (500, "send media failed: ilink error -14: session expired", True, 100, True),
        (500, "send failed: dial tcp: connection refused", False, 30 * 3600, False),
        # Bare legacy "send failed:" only counts as window expiry when token is stale (>= 20h)
        (500, "send failed:", False, 25 * 3600, True),
        (500, "send failed:", False, 3600, False),
    ]
    for code, detail, is_media, age_s, want in cases:
        assert alwayson._is_wechat_window_error(
            code, detail, is_media=is_media, token_age_seconds=age_s
        ) is want, (code, detail, is_media, age_s)

    # Structured JSON error + ret preservation: {"error":"send failed:","ret":-20} must NOT drop ret=-20
    assert "ret=-20" in alwayson._read_http_error_detail(
        make_http_err(500, json.dumps({"error": "send failed:", "ret": -20}))
    )
    assert "ret=-14" in alwayson._read_http_error_detail(
        make_http_err(500, json.dumps({"error": "send failed: rejected", "ret": -14}))
    )

    # 1) Upstream iLink rejection -> window_expired=True + parsed body
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(make_http_err(500, json.dumps({"error": "send failed: ilink error -2: context_token expired"}))),
    )
    with pytest.raises(alwayson.WeChatDeliveryError) as exc1:
        alwayson._push_wechat("hello")
    assert exc1.value.status_code == 500
    assert exc1.value.window_expired is True
    assert "ilink error -2" in str(exc1.value)

    # 2) Empty payload after stripping unknown sticker raises EmptyWeChatPayloadError
    with pytest.raises(alwayson.EmptyWeChatPayloadError):
        alwayson._push_wechat("[STICKER:unknown]")

    # 3) Daytime multi-chunk direct send: chunk 1 ok, chunk 2 returns non-dict JSON `null` ->
    #    queue_or_push saves only chunk 2 and returns partial_queued, flush_pending sends only chunk 2 (no replay of A)
    sent_payloads = []
    fail_second = {"mode": "null_json"}

    class _JsonResp:
        def __init__(self, raw_bytes):
            self._raw = raw_bytes
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self._raw

    def fake_urlopen(req, timeout=20):
        body = json.loads(req.data.decode("utf-8"))
        if body["text"].startswith("B") and fail_second["mode"] == "null_json":
            fail_second["mode"] = "ok"
            return _JsonResp(b"null")
        sent_payloads.append(body["text"])
        return _JsonResp(b'{"status":"ok"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    db = sqlite3.connect(":memory:")
    alwayson.initialize(db)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)
    assert alwayson.queue_or_push(db, ("A" * 1000) + "\n\n" + ("B" * 1000)) == "partial_queued"
    assert sent_payloads == ["A" * 1000]
    alwayson.flush_pending(db)
    assert sent_payloads == ["A" * 1000, "B" * 1000]

    # 4) Interactive queue receiving unknown-sticker-only reply falls back cleanly and never blocks next reply
    import router_core
    qdir = tmp_path / "wq"
    for d in ("pending", "processing", "done"):
        (qdir / d).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(router_core, "WECHAT_QUEUE", qdir)
    monkeypatch.setattr(router_core, "wechat_log", lambda *a, **kw: None)
    delivered_interactive = []
    monkeypatch.setattr(alwayson, "_push_wechat", lambda txt: (
        (_ for _ in ()).throw(alwayson.EmptyWeChatPayloadError("empty"))
        if txt == "[STICKER:unknown]" else delivered_interactive.append(txt)
    ))
    p1 = qdir / "processing" / "1.json"
    p1.write_text(json.dumps({"id": "1", "status": "ok", "reply": "[STICKER:unknown]"}), encoding="utf-8")
    p2 = qdir / "processing" / "2.json"
    p2.write_text(json.dumps({"id": "2", "status": "ok", "reply": "正常回复"}), encoding="utf-8")
    assert router_core._deliver_wechat_reply(p1, json.loads(p1.read_text(encoding="utf-8")), allow_send=True) is True
    assert router_core._deliver_wechat_reply(p2, json.loads(p2.read_text(encoding="utf-8")), allow_send=True) is True
    assert len(delivered_interactive) == 2 and delivered_interactive[1] == "正常回复"


@pytest.mark.parametrize("actions, retry_503, expected_attempts", [
    pytest.param(("notice",), False, ["首批汇报"], id="notice"),
    pytest.param(("notice",), True, ["首批汇报", "首批汇报"], id="notice-503"),
    pytest.param(("ask",), False, ["完成回执"], id="resolved-request"),
    pytest.param(("ask",), True, ["首批汇报", "首批汇报", "完成回执"], id="request-503"),
    pytest.param(("ask", "notice"), False, ["首批汇报", "完成回执"], id="mixed"),
])
def test_inbox_replay_only_discards_resolved_requests(
    router_db, tmp_path, monkeypatch, actions, retry_503, expected_attempts
):
    import io
    import urllib.error

    import alwayson
    import casebook
    import inbox_review

    core, c = router_db
    inbox_review.initialize(c)
    core.save(c, "wechat-ready", "1")
    monkeypatch.setattr(inbox_review.xc, "in_quiet_hours", lambda: False)
    monkeypatch.setattr(inbox_review.xc, "xiaor_home", lambda: tmp_path)
    monkeypatch.setattr(inbox_review.xc, "load_config", lambda: {"paths": {"weclaw_dir": str(tmp_path)}})
    token = tmp_path / "context-tokens.json"
    token.write_text("{}")
    os.utime(token, (1700000000, 1700000000))
    if not retry_503:
        alwayson._record_wechat_window_block(c, "ret=-2")

    attempts = []
    reviews = iter(["首批汇报", "完成回执"])
    monkeypatch.setattr(inbox_review, "review", lambda db, sid: next(reviews))

    def send(text):
        attempts.append(text)
        if retry_503 and len(attempts) == 1:
            raise urllib.error.HTTPError("https://example.invalid", 503, "unavailable", {}, io.BytesIO(b"{}"))
        return {"status": "ok"}

    monkeypatch.setattr(inbox_review, "send", send)
    for action in actions:
        casebook.typed(c, "demo", action, action, "需要确认" if action == "ask" else "新结果")
    inbox_review.run(c)
    assert tuple(c.execute("select state, sends from inbox_batch").fetchone()) == ("outbox", int(retry_503))

    # A later completion closes the original request and is itself worth delivering.
    if "ask" in actions:
        casebook.typed(c, "demo", "ask", "done", "已交付")
        if not retry_503:
            inbox_review.run(c)
            assert c.execute("select count(*) from inbox_batch where state='outbox'").fetchone()[0] == 2
    assert attempts == (["首批汇报"] if retry_503 else [])
    if not retry_503:
        os.utime(token, (1700001000, 1700001000))
    inbox_review.run(c)
    if "ask" in actions:
        inbox_review.run(c)
    assert attempts == expected_attempts
    rows = [tuple(r) for r in c.execute("select state, tries, sends from inbox_batch order by rowid")]
    first_sends = expected_attempts.count("首批汇报")
    expected = [("sent" if first_sends else "quiet", 1, first_sends)]
    if "ask" in actions:
        expected.append(("sent", 1, 1))
    assert rows == expected


def test_inbox_upgrade_preserves_outbox_without_review_snapshot(router_db, monkeypatch):
    import casebook
    import inbox_review

    core, c = router_db
    core.save(c, "wechat-ready", "1")
    casebook.typed(c, "demo", "report", "notice", "已完成")
    c.executescript("""
        create table inbox_batch(id text primary key, state text, tries integer default 0,
            sends integer default 0, message text default '', detail text default '');
        insert into inbox_batch values('old','outbox',1,0,'旧汇报','');
        create table inbox_queue(event integer, version integer, batch text, primary key(event,version));
        insert into inbox_queue select id,0,'old' from events where source='worker:demo:report';
    """)
    inbox_review.initialize(c)
    inbox_review.initialize(c)
    monkeypatch.setattr(inbox_review.xc, "in_quiet_hours", lambda: False)
    attempts = []
    monkeypatch.setattr(inbox_review, "send", lambda text: attempts.append(text) or {"status": "ok"})
    inbox_review.run(c)
    assert attempts == ["旧汇报"]
    assert tuple(c.execute("select state,tries,sends from inbox_batch").fetchone()) == ("sent", 1, 1)


def test_inbox_prompts_label_sent_and_deferred_batches(router_db, tmp_path, monkeypatch):
    import casebook
    import inbox_review

    _, c = router_db
    inbox_review.initialize(c)
    casebook.typed(c, "demo", "update", "notice", "新进展")
    inbox_review.collect(c)
    sid = inbox_review.next_batch(c)
    sent_at = int(time.time()) - 60
    with c:
        c.executemany("insert into inbox_batch(id,state,message,sent_at) values(?,?,?,?)", [
            ("a", "sent", "汇报甲", sent_at), ("b", "outbox", "汇报乙", None),
        ])
    monkeypatch.setattr(inbox_review, "CONF", tmp_path)
    (tmp_path / "model.json").write_text(json.dumps({"model": "demo", "token": "test"}))
    monkeypatch.setattr(inbox_review, "PERSONA", SimpleNamespace(read_text=lambda: "demo"))
    prompts = []

    def gemini(prompt, persona):
        prompts.append(prompt)
        raise RuntimeError("exercise fallback")

    def claude(cfg, headers, body, **kwargs):
        prompts.append(body["messages"][0]["content"])
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "无需推送"}]}

    monkeypatch.setattr(inbox_review.alwayson, "review_batch_with_gemini", gemini)
    monkeypatch.setattr(inbox_review, "model_request", claude)
    assert inbox_review.review(c, sid) == ""
    assert len(prompts) == 2
    for prompt in prompts:
        assert any("已发送" in line and "汇报甲" in line for line in prompt.splitlines())
        assert any("待补推" in line and "汇报乙" in line for line in prompt.splitlines())


def test_wechat_window_defer_alert_and_auto_flush_on_token_refresh(tmp_path, monkeypatch):
    import alwayson
    import evolve_client

    home = tmp_path / "agents"
    (home / "router" / "evolve").mkdir(parents=True)
    weclaw = tmp_path / "weclaw"
    weclaw.mkdir()
    tok = weclaw / "context-tokens.json"
    tok.write_text('{"u":"old"}', encoding="utf-8")
    os.utime(tok, (1700000000, 1700000000))

    cfg = {"paths": {"weclaw_dir": str(weclaw)}}
    monkeypatch.setenv("XIAOR_HOME", str(home))
    monkeypatch.setattr(alwayson.xc, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(alwayson.xc, "xiaor_home", lambda: home)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)

    # Pre-seed an unrelated alert containing Unicode U+2028 AND a malformed kind + raw invalid UTF-8 line
    alerts_path = home / "router" / "evolve" / "alerts.jsonl"
    u2028_line = (json.dumps({
        "id": "alrt-keep-1", "ts": "2026-12-17T00:00:00+00:00", "level": "info",
        "kind": "evolve_done", "title": "Keep\u2028Me", "body": "safe", "acked": False, "acked_at": "",
    }, ensure_ascii=False) + "\n").encode("utf-8")
    bad_kind_line = (json.dumps({
        "id": "alrt-bad-kind", "ts": "2026-12-17T00:00:01+00:00", "level": "info",
        "kind": ["unhashable"], "title": "BadKind", "body": "x", "acked": False, "acked_at": "",
    }) + "\n").encode("utf-8")
    raw_corrupt = b"\xff\xfe not json\n"
    alerts_path.write_bytes(u2028_line + bad_kind_line + raw_corrupt)

    db = sqlite3.connect(":memory:")
    alwayson.initialize(db)

    # Insert a near-TTL (35h59m) pending row with SAME text -> dedupe MUST refresh created_at so it won't expire
    with db:
        db.execute("insert into pending_messages(text,created_at) values('早报1', datetime('now', '-35 hours', '-59 minutes'))")

    push_calls = []

    def fail_window(text):
        push_calls.append(text)
        raise alwayson.WeChatDeliveryError(
            "HTTP 500: send failed: ilink error -2", status_code=500,
            detail="send failed: ilink error -2", window_expired=True,
        )

    monkeypatch.setattr(alwayson, "_push_wechat", fail_window)
    assert alwayson.queue_or_push(db, "早报1") == "deferred_window"
    assert len(push_calls) == 1
    # Verify created_at of '早报1' was refreshed to recent (not >35h old)
    age_s = db.execute(
        "select (julianday('now') - julianday(created_at)) * 86400 from pending_messages where text='早报1' and status='pending'"
    ).fetchone()[0]
    assert age_s < 120
    orig_blocked_at = alwayson._setting_get(db, "wechat_window_blocked_at")

    # Alternating urgent A, B, A, B must only emit 2 urgent alerts (no spam) and never push back blocked_at
    assert alwayson.queue_or_push(db, "早报2") == "deferred_window"
    assert alwayson.queue_or_push(db, "高优告警A", urgent=True) == "deferred_window"
    assert alwayson.queue_or_push(db, "高优告警B", urgent=True) == "deferred_window"
    assert alwayson.queue_or_push(db, "高优告警A", urgent=True) == "deferred_window"
    assert alwayson.queue_or_push(db, "高优告警B", urgent=True) == "deferred_window"
    assert len(push_calls) == 1
    assert alwayson._setting_get(db, "wechat_window_blocked_at") == orig_blocked_at

    # patrol excludes wechat_window and tolerates non-string kind without TypeError
    assert evolve_client.unread_alert_count(home, exclude_kinds=("wechat_window",)) == 2
    assert evolve_client.unread_alert_count(home) == 5  # 2 existing + 1 window + 2 unique urgent (A, B)

    # flush_pending while token mtime unchanged -> 0 gateway calls
    alwayson.flush_pending(db)
    assert len(push_calls) == 1

    # CAS guard: M2 establishes its own block, then stale M1 failure arrives -> MUST NOT clear M2 block
    os.utime(tok, (1700001000, 1700001000))
    m2_mtime = alwayson._wechat_context_token_mtime()
    assert alwayson._record_wechat_window_block(db, "ilink error -2", expected_mtime=m2_mtime, touch_blocked_at=True) is True
    assert alwayson._wechat_window_blocked(db) is True
    assert alwayson._record_wechat_window_block(
        db, "ilink error -2", expected_mtime="1700000000000000000", touch_blocked_at=True
    ) is False
    assert alwayson._wechat_window_blocked(db) is True  # M2 block preserved!

    # Same-mtime 6h reprobe succeeds, first ACK raises OSError -> ack_pending persists and retries on empty queue!
    with db:
        db.execute("insert or replace into settings(k,v) values('wechat_window_blocked_at',?)", (str(int(time.time()) - 7 * 3600),))
    delivered = []
    monkeypatch.setattr(alwayson, "_push_wechat", delivered.append)
    orig_ack = evolve_client.ack_alerts_by_kind
    monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", lambda *a, **kw: (_ for _ in ()).throw(OSError("lock busy")))
    alwayson.flush_pending(db)
    assert delivered == ["早报1", "早报2", "高优告警A", "高优告警B"]
    assert alwayson._setting_get(db, "wechat_window_ack_pending") == "1"

    # Next flush on empty queue WITH SAME mtime retries ACK and succeeds, preserving raw bytes of unrelated lines
    monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", orig_ack)
    alwayson.flush_pending(db)
    assert alwayson._setting_get(db, "wechat_window_ack_pending") == ""
    assert alwayson._setting_get(db, "wechat_window_alerted_mtime") == ""
    assert evolve_client.unread_alert_count(home) == 2
    after_bytes = alerts_path.read_bytes()
    assert u2028_line in after_bytes
    assert bad_kind_line in after_bytes
    assert raw_corrupt in after_bytes


def test_briefing_deferred_window_marks_sent_and_watch_inbox_respect_window(router_db, tmp_path, monkeypatch):
    import io
    import urllib.error
    from datetime import datetime

    import alwayson
    import evolve_client
    import inbox_review
    import patrol
    import watch

    _core, c = router_db
    home = tmp_path / "agents"
    (home / "router" / "evolve").mkdir(parents=True)
    weclaw = tmp_path / "weclaw"
    weclaw.mkdir()
    (weclaw / "router-owner.json").write_text(json.dumps({"User": "u1@im.wechat"}), encoding="utf-8")
    tok = weclaw / "context-tokens.json"
    tok.write_text('{"u":"old"}', encoding="utf-8")
    os.utime(tok, (1700000000, 1700000000))

    cfg = {
        "paths": {"weclaw_dir": str(weclaw)},
        "channels": {"wechat_enabled": True, "wechat_api": "http://127.0.0.1:18012/api/send"},
        "patrol": {"enabled": True, "update_summary_md": False, "briefing_times": ["11:30"]},
    }
    monkeypatch.setenv("XIAOR_HOME", str(home))
    monkeypatch.setattr(alwayson.xc, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(alwayson.xc, "xiaor_home", lambda: home)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)
    monkeypatch.setattr(watch.xc, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(watch.xc, "in_quiet_hours", lambda *a, **kw: False)
    monkeypatch.setattr(inbox_review.xc, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(inbox_review.xc, "in_quiet_hours", lambda *a, **kw: False)

    # 1) Real queue_or_push through patrol.run_briefing -> returns 0, marks briefings_sent, second --if-due skips
    monkeypatch.setattr(patrol, "_state_dir", lambda _cfg: tmp_path)
    monkeypatch.setattr(patrol, "_collect_briefing_snapshot", lambda *args: {})
    data = {"headline": "headline", "wechat_text": "午间简报正文", "board_line": "line", "summary_md": "summary"}
    monkeypatch.setattr(patrol, "_deterministic_briefing", lambda *args: data)
    monkeypatch.setattr(patrol, "_append_board", lambda *args: None)
    history = []
    monkeypatch.setattr(patrol, "_append_history", lambda *args: history.append(args))
    monkeypatch.setattr(patrol, "_push_via_alwayson", lambda _cfg, text, urgent=False: alwayson.queue_or_push(c, text, urgent=urgent))
    monkeypatch.setattr(alwayson, "_push_wechat", lambda _t: (_ for _ in ()).throw(
        alwayson.WeChatDeliveryError("HTTP 500: ilink error -2", status_code=500, detail="ilink error -2", window_expired=True)
    ))
    assert patrol.run_briefing(cfg, slot="11:30", no_llm=True) == 0
    assert len(patrol._load_state(cfg)["briefings_sent"]) == 1
    assert history and history[-1][2] == "warn"
    assert evolve_client.unread_alert_count(home, exclude_kinds=("wechat_window",)) == 0
    # Second --if-due in the same slot must be skipped (0 additional LLM/push)
    assert patrol._match_due_slot(cfg, patrol._load_state(cfg), datetime.now(patrol.xc.get_tz(cfg)).replace(hour=11, minute=35)) is None

    # 2) watch.send_verified while blocked -> does NOT raise (preserves watch heartbeat)
    watch_calls = []
    monkeypatch.setattr(watch, "read_json", lambda *a, **kw: watch_calls.append(a) or {"status": "ok"})
    watch.send_verified(c, [(1, {"notice": "n", "items": []}, [])], "msg", [], datetime.now(patrol.xc.get_tz(cfg)))
    assert watch_calls == []

    # 3) inbox_review when window expires on send -> keeps state='outbox' and does NOT burn sends budget
    alwayson._clear_wechat_window_block(c, ack_alert=True)
    inbox_review.initialize(c)
    with c:
        c.execute("insert or replace into settings(k,v) values('wechat-ready','1')")
        c.execute("insert into inbox_batch(id,state,tries,sends,message,detail) values('b1','outbox',1,0,'汇报','')")
    monkeypatch.setattr(inbox_review, "collect", lambda _c: None)
    monkeypatch.setattr(
        inbox_review, "send",
        lambda _t: (_ for _ in ()).throw(urllib.error.HTTPError(
            "http://127.0.0.1:18012/api/send", 500, "Internal Server Error", {},
            io.BytesIO(b'{"error":"send failed: ilink error -2"}'),
        )),
    )
    inbox_review.run(c)
    row = c.execute("select state, sends, detail from inbox_batch where id='b1'").fetchone()
    assert row[0] == "outbox" and row[1] == 0 and "deferred_window" in row[2]

    # 4) While window is blocked, a newly arrived 'ready' batch MUST still be reviewed (no head-of-line blocking)
    reviewed = []
    with c:
        c.execute("insert into inbox_batch(id,state,tries,sends,message,detail) values('b2','ready',0,0,'','')")
    monkeypatch.setattr(inbox_review, "review", lambda _c, sid: reviewed.append(sid) or "新批次汇报")
    inbox_review.run(c)
    assert reviewed == ["b2"]
    row2 = c.execute("select state, sends, message from inbox_batch where id='b2'").fetchone()
    assert tuple(row2) == ("outbox", 0, "新批次汇报")


@pytest.fixture
def wechat_delivery(tmp_path, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    import alwayson

    (tmp_path / "router-owner.json").write_text('{"User":"demo"}', encoding="utf-8")
    cfg = {"paths": {"weclaw_dir": str(tmp_path)}, "channels": {"wechat_api": "https://wechat.invalid/send"}}
    monkeypatch.setattr(alwayson.xc, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)
    attempts, failures = [], {}

    def fake_urlopen(req, timeout):
        text = json.loads(req.data)["text"]
        attempts.append(text)
        if text in failures:
            failure = failures[text]
            if isinstance(failure, Exception):
                raise failure
            code, body = failure
            raise urllib.error.HTTPError(req.full_url, code, "rejected", {}, io.BytesIO(json.dumps(body).encode()))
        return io.BytesIO(b'{"status":"ok"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    db = sqlite3.connect(":memory:")
    alwayson.initialize(db)
    try:
        yield db, attempts, failures
    finally:
        db.close()


@pytest.mark.parametrize("body, expired", [
    ({"error": "x" * 233, "ret": -20}, False),
    ({"error": "x" * 243, "ret": -14}, True),
    ({"error": "x" * 1500, "errcode": -2}, True),
    ({"error": "send failed: ret=-20", "ret": -2}, True),
    ({"error": "send failed: ret=-2", "ret": -20}, False),
    ({"error": "x" * 1500, "errmsg": "rate limit", "errcode": -2}, False),
])
def test_wechat_classifies_complete_http_error_before_truncation(wechat_delivery, body, expired):
    import alwayson

    _, _, failures = wechat_delivery
    failures["probe"] = (500, body)
    with pytest.raises(alwayson.WeChatDeliveryError) as exc:
        alwayson._push_wechat("probe")
    assert exc.value.window_expired is expired
    assert json.loads(exc.value.detail.raw) == body
    assert exc.value.detail.codes == {k: body[k] for k in ("ret", "errcode") if k in body}
    assert len(str(exc.value)) <= len("HTTP 500: ") + 240


def test_wechat_long_paragraph_keeps_utf8_boundaries(wechat_delivery):
    import alwayson

    db, attempts, _ = wechat_delivery
    text = "A" * 1499 + "🌱中文" * 380
    assert alwayson.queue_or_push(db, text) == "sent"
    assert all(0 < len(part.encode("utf-8")) <= 1500 for part in attempts)
    assert "".join(attempts) == text


def test_wechat_long_paragraph_retries_exact_remaining_text(wechat_delivery):
    import alwayson

    db, attempts, failures = wechat_delivery
    prefix = "甲" * 499
    tail = "🌱" * 375 + "乙" * 50
    failures[tail[:375]] = (503, {"error": "busy"})
    assert alwayson.queue_or_push(db, prefix + tail) == "partial_queued"
    assert db.execute("select text from pending_messages").fetchone() == (tail,)
    failures.clear()
    alwayson.flush_pending(db)
    assert attempts == [prefix, tail[:375], tail[:375], tail[375:]]


@pytest.mark.parametrize("status, detail", [
    (400, "bad request"), (413, "bad request"), (409, "invalid payload"), (409, "text too long"),
])
def test_wechat_permanent_tail_failure_does_not_block_queue(wechat_delivery, status, detail):
    import alwayson

    db, attempts, failures = wechat_delivery
    first, tail = "A" * 1000, "B" * 1000
    failures[tail] = (status, {"error": detail})
    assert alwayson.queue_or_push(db, first + "\n\n" + tail) == "partial_queued"
    alwayson._enqueue_pending_message(db, "C")
    alwayson.flush_pending(db)
    assert attempts == [first, tail, tail, "C"]
    assert db.execute("select text,status from pending_messages order by id").fetchall() == [
        (tail, "failed"), ("C", "sent")
    ]


def test_wechat_wrapped_payload_rejection_retries_without_blocking_next_row(wechat_delivery):
    import alwayson

    db, attempts, failures = wechat_delivery
    failures["B"] = (500, {"error": "send failed: text too long"})
    alwayson._enqueue_pending_message(db, "B")
    alwayson._enqueue_pending_message(db, "C")
    with pytest.raises(alwayson.WeChatDeliveryError):
        alwayson.flush_pending(db)
    assert attempts == ["B", "C"]
    assert db.execute("select status from pending_messages order by id").fetchall() == [("pending",), ("sent",)]
    failures.clear()
    alwayson.flush_pending(db)
    assert attempts == ["B", "C", "B"]


def test_wechat_window_rejection_takes_priority_over_bad_request(wechat_delivery):
    import alwayson

    db, attempts, failures = wechat_delivery
    failures["A"] = (400, {"error": "invalid context_token", "ret": -2})
    alwayson._enqueue_pending_message(db, "A")
    alwayson._enqueue_pending_message(db, "B")
    alwayson.flush_pending(db)
    assert alwayson._wechat_window_blocked(db)
    assert attempts == ["A"]
    assert db.execute("select status from pending_messages").fetchall() == [("pending",), ("pending",)]


@pytest.mark.parametrize("status", [429, 500, 503, None])
def test_wechat_transient_failure_retries_pending_message(wechat_delivery, status):
    import alwayson

    db, attempts, failures = wechat_delivery
    failures["retry"] = (status, {"error": "service busy"}) if status else TimeoutError("timed out")
    alwayson._enqueue_pending_message(db, "retry")
    with pytest.raises(alwayson.WeChatDeliveryError if status else TimeoutError):
        alwayson.flush_pending(db)
    assert db.execute("select status from pending_messages").fetchone() == ("pending",)
    assert not alwayson._wechat_window_blocked(db)
    failures.clear()
    alwayson.flush_pending(db)
    assert attempts == ["retry", "retry"]
    assert db.execute("select status from pending_messages").fetchone() == ("sent",)


@pytest.fixture
def wechat_reminder(router_db, tmp_path, monkeypatch):
    from datetime import datetime

    import alwayson

    core, db = router_db
    core.save(db, "wechat-ready", "1")
    cfg = alwayson.xc.load_config()
    cfg["channels"]["wechat_enabled"] = True
    cfg["paths"]["weclaw_dir"] = str(tmp_path)
    persona = tmp_path / "persona.md"
    persona.write_text("称呼他“船长”\n", encoding="utf-8")
    cfg["identity"]["persona_path"] = str(persona)
    monkeypatch.setattr(alwayson.xc, "load_config", lambda: cfg)
    sent = []
    monkeypatch.setattr(alwayson, "_push_wechat", sent.append)
    now = datetime(2026, 1, 2, 12, tzinfo=alwayson.xc.get_tz(cfg))
    monkeypatch.setattr(alwayson.time, "time", now.timestamp)
    token = tmp_path / "context-tokens.json"
    token.write_text("{}")

    def set_age(hours):
        stamp = now.timestamp() - hours * 3600
        os.utime(token, (stamp, stamp))
        return str(token.stat().st_mtime_ns)

    def remind(hour=12, minute=0, conn=db):
        return alwayson.maybe_remind_wechat_window(conn, cfg=cfg, now_dt=now.replace(hour=hour, minute=minute))

    set_age(20)
    return SimpleNamespace(db=db, cfg=cfg, sent=sent, token=token, set_age=set_age, remind=remind)


def test_wechat_window_reminder_once_per_token(wechat_reminder, monkeypatch):
    import alwayson

    w = wechat_reminder
    assert w.remind() == "sent:regular"
    assert w.sent[0].startswith("船长") and "24" in w.sent[0] and "[STICKER:" not in w.sent[0]
    assert w.remind().startswith("skip:")
    new_mtime = w.set_age(1)
    assert w.remind().startswith("skip:")
    assert len(w.sent) == 1
    next_check = time.time() + 19 * 3600
    monkeypatch.setattr(alwayson.time, "time", lambda: next_check)
    assert w.remind() == "sent:regular"
    assert len(w.sent) == 2
    assert alwayson._setting_get(w.db, "wechat_window_reminded_mtime") == new_mtime


def test_wechat_window_reminder_quiet_hours(wechat_reminder):
    w = wechat_reminder
    w.set_age(21)
    assert w.remind(2).startswith("skip:")
    assert not w.sent
    w.set_age(21.5)
    assert w.remind(9, 5) == "sent:regular"
    assert w.remind(9, 5).startswith("skip:")
    assert len(w.sent) == 1


@pytest.mark.parametrize("start,end,hour,minute,age,expected", [
    ("00:00", "09:00", 22, 45, 15, True),
    ("00:00", "09:00", 22, 45, 9.75, False),  # 20h at quiet end
    ("00:00", "09:00", 22, 45, 12.5, False),  # under 23h even though already over 12h
    ("00:00", "09:00", 22, 30, 12.5, True),  # exactly 90 min and 23h
    ("00:00", "09:00", 22, 29, 15, False),
    ("23:00", "08:00", 22, 0, 15, True),
    ("23:00", "11:00", 22, 0, 11.75, False),
    ("13:00", "14:00", 12, 30, 21.5, True),
])
def test_wechat_window_reminder_pre_quiet(wechat_reminder, start, end, hour, minute, age, expected):
    w = wechat_reminder
    w.cfg["patrol"]["quiet_hours"] = {"start": start, "end": end}
    if start == "13:00":
        w.cfg["channels"]["wechat_window_remind_hours"] = 22
    w.set_age(age)
    result = w.remind(hour, minute)
    if expected:
        assert result == "sent:pre_quiet"
        assert len(w.sent) == 1 and w.sent[0].startswith("船长") and "[STICKER:" not in w.sent[0]
    else:
        assert result.startswith("skip:") and not w.sent


def test_wechat_window_reminder_guards(wechat_reminder):
    import alwayson

    w = wechat_reminder
    for key in ("wechat_enabled", "wechat_window_remind_enabled"):
        w.cfg["channels"][key] = False
        assert w.remind().startswith("skip:")
        w.cfg["channels"][key] = True
    w.set_age(23.8)
    assert w.remind().startswith("skip:")
    w.set_age(21)
    alwayson._record_wechat_window_block(w.db, "ret=-2", cfg=w.cfg)
    assert w.remind().startswith("skip:")
    alwayson._clear_wechat_window_block(w.db, ack_alert=True)
    w.token.unlink()
    assert w.remind().startswith("skip:")
    w.token.touch()
    w.set_age(21)
    with w.db:
        w.db.execute("delete from settings where k='wechat-ready'")
    assert w.remind().startswith("skip:")
    assert not w.sent
    assert not alwayson._setting_get(w.db, "wechat_window_reminded_mtime")


def test_wechat_window_reminder_invalid_thresholds(wechat_reminder):
    w = wechat_reminder
    w.cfg["channels"].update(wechat_window_remind_hours="oops", wechat_window_max_hours=24,
                             wechat_window_pre_quiet_lead_minutes=-1)
    w.set_age(23.9)
    assert w.remind().startswith("skip:")
    w.set_age(15)
    assert w.remind(22, 45) == "sent:pre_quiet"
    w.cfg["channels"].update(wechat_window_remind_hours=0, wechat_window_max_hours=float("nan"))
    w.set_age(20)
    assert w.remind() == "sent:regular"


@pytest.mark.parametrize("change", ["block", "refresh"])
def test_wechat_window_reminder_rechecks_after_waiting_for_lock(wechat_reminder, router_db, monkeypatch, change):
    import alwayson

    w = wechat_reminder
    core, _ = router_db
    other = sqlite3.connect(core.STATE / "router.sqlite", timeout=0)
    begin = alwayson._begin_immediate

    def before_begin(conn):
        if conn is w.db:
            if change == "block":
                alwayson._record_wechat_window_block(other, "ret=-2", cfg=w.cfg)
            else:
                w.set_age(0)
        begin(conn)

    monkeypatch.setattr(alwayson, "_begin_immediate", before_begin)
    try:
        assert w.remind().startswith("skip:")
    finally:
        other.close()
    assert not w.sent
    assert not alwayson._setting_get(w.db, "wechat_window_reminded_mtime")


@pytest.mark.parametrize("expired", [True, False])
def test_wechat_window_reminder_failure_preserves_watch_heartbeat(wechat_reminder, tmp_path, monkeypatch, expired):
    import alwayson
    import session_history
    import watch

    w = wechat_reminder
    w.cfg["patrol"]["quiet_hours"] = {"start": "00:00", "end": "00:00"}
    timeline = []
    monkeypatch.setattr(watch, "STATE", tmp_path / "state")
    monkeypatch.setattr(alwayson, "fire_due_timers", lambda *args, **kwargs: None)
    for module, step in ((session_history, "sync_wechat"), (watch, "collect"),
                         (watch, "completions"), (watch.casebook, "run_handoffs")):
        monkeypatch.setattr(module, step, lambda *args: None)
    monkeypatch.setattr(watch, "deliver", lambda c: timeline.append("deliver"))
    monkeypatch.setattr(watch.evolve_client, "write_heartbeat", lambda *a, **kw: timeline.append(kw["source"]))
    remind = alwayson.maybe_remind_wechat_window

    def observed(c):
        result = remind(c)
        timeline.append(result)
        return result

    def fail(text):
        w.sent.append(text)
        if expired:
            raise alwayson.WeChatDeliveryError("HTTP 500", status_code=500, detail="ret=-2", window_expired=True)
        raise alwayson.WeChatDeliveryError("HTTP 503", status_code=503)

    monkeypatch.setattr(alwayson, "maybe_remind_wechat_window", observed)
    monkeypatch.setattr(alwayson, "_push_wechat", fail)
    watch.run_watch(w.db)
    assert len(timeline) == 3 and timeline[0] == "deliver" and timeline[2] == "watch"
    assert not w.db.execute("select 1 from pending_messages").fetchone()
    assert alwayson._wechat_window_blocked(w.db) is expired
    marker = alwayson._setting_get(w.db, "wechat_window_reminded_mtime")
    monkeypatch.setattr(alwayson, "_push_wechat", w.sent.append)
    if expired:
        assert timeline[1] == "deferred_window"
        assert marker == str(w.token.stat().st_mtime_ns)
        assert alwayson._setting_get(w.db, "wechat_window_blocked_detail") == "ret=-2"
        assert remind(w.db).startswith("skip:") and len(w.sent) == 1
    else:
        assert timeline[1].startswith("error:") and not marker
        assert remind(w.db) == "sent:regular" and len(w.sent) == 2


def test_wechat_window_reminder_late_failure_preserves_new_claim(wechat_reminder, router_db, monkeypatch):
    import alwayson

    w = wechat_reminder
    w.set_age(21)
    core, _ = router_db
    other = sqlite3.connect(core.STATE / "router.sqlite", timeout=0)
    results = []

    def late_failure(text):
        monkeypatch.setattr(alwayson, "_push_wechat", w.sent.append)
        results.append(w.remind(conn=other))  # Same generation is reserved before network I/O.
        w.set_age(20)
        results.append(w.remind(conn=other))
        raise TimeoutError("old request timed out")

    monkeypatch.setattr(alwayson, "_push_wechat", late_failure)
    try:
        assert w.remind().startswith("error:")
    finally:
        other.close()
    assert results[0].startswith("skip:") and results[1] == "sent:regular"
    assert w.remind().startswith("skip:") and len(w.sent) == 1


@pytest.mark.parametrize("race", ["late_success", "late_emit", "pre_transaction", "during_ack", "retry_ack"])
def test_wechat_stale_sender_cannot_clear_new_window(tmp_path, monkeypatch, race):
    """Interleave two independent SQLite connections at specific transaction / file boundaries."""
    import alwayson
    import evolve_client

    token = tmp_path / "context-tokens.json"
    token.write_text("{}")
    os.utime(token, (1700000000, 1700000000))
    monkeypatch.setattr(alwayson.xc, "load_config", lambda: {"paths": {"weclaw_dir": str(tmp_path)}})
    monkeypatch.setattr(alwayson.xc, "xiaor_home", lambda: tmp_path)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)
    old = sqlite3.connect(tmp_path / "state.db", timeout=0)
    new = sqlite3.connect(tmp_path / "state.db", timeout=0)
    alwayson.initialize(old)
    m1 = alwayson._wechat_context_token_mtime()
    log = tmp_path / "router/evolve/alerts.jsonl"
    m2 = None

    def block_new():
        nonlocal m2
        os.utime(token, (1700001000, 1700001000))
        m2 = alwayson._wechat_context_token_mtime()
        alwayson._record_wechat_window_block(new, "ret=-14", expected_mtime=m2)

    try:
        if race == "late_success":
            monkeypatch.setattr(alwayson, "_push_wechat", lambda text: block_new())
            assert alwayson.queue_or_push(old, "test") == "sent"
        elif race == "pre_transaction":
            begin = alwayson._begin_immediate

            def before_begin(c):
                if c is old and m2 is None:
                    block_new()
                begin(c)

            monkeypatch.setattr(alwayson, "_begin_immediate", before_begin)
            assert not alwayson._record_wechat_window_block(old, "ret=-2", expected_mtime=m1)
        elif race == "late_emit":
            emit = evolve_client.emit_alert

            def delayed_emit(*args, **kwargs):
                if m2 is None:
                    block_new()
                return emit(*args, **kwargs)

            monkeypatch.setattr(evolve_client, "emit_alert", delayed_emit)
            alwayson._record_wechat_window_block(old, "ret=-2", expected_mtime=m1)
        else:
            alwayson._record_wechat_window_block(old, "ret=-2", expected_mtime=m1)
            ack = evolve_client.ack_alerts_by_kind

            def delayed_ack(*args, **kwargs):
                block_new()
                if race == "retry_ack":
                    raise OSError("busy")
                return ack(*args, **kwargs)

            monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", delayed_ack)
            alwayson._clear_wechat_window_block(old, ack_alert=True, expected_mtime=m1)
            monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", ack)
            if race == "retry_ack":
                pending = json.loads(alwayson._setting_get(old, "wechat_window_ack_pending_ids"))
                assert [entry["mtime"] for entry in pending.values()] == [m1]
                assert evolve_client.unread_alert_count(tmp_path) == 2
                alwayson.flush_pending(old)

        assert m2 and m1 != m2
        assert alwayson._wechat_window_blocked(old)
        assert alwayson._setting_get(old, "wechat_window_blocked_mtime") == m2
        assert alwayson._setting_get(old, "wechat_window_alerted_mtime") == m2
        assert not alwayson._setting_get(old, "wechat_window_ack_pending_ids")
        alerts = [json.loads(line) for line in log.read_bytes().splitlines()]
        assert len(alerts) == (1 if race in ("late_success", "pre_transaction") else 2)
        unread = [row for row in alerts if not row["acked"]]
        assert len(unread) == 1 and "ret=-14" in unread[0]["body"]
        assert json.loads(alwayson._setting_get(old, "wechat_window_alert_ids")) == {unread[0]["id"]: m2}
    finally:
        old.close()
        new.close()


def test_wechat_ack_filter_preserves_other_ids_and_unrelated_bytes(tmp_path):
    import evolve_client

    alert = evolve_client.emit_alert(tmp_path, "warning", "wechat_window", "first", "old")
    path = tmp_path / "router/evolve/alerts.jsonl"
    preserved = (
        b'\xff\n{"kind":"wechat_window","id":[]}\n'
        + '{"kind":"wechat_window", "id":"new", "body":"a\u2028b"}'.encode()
    )
    path.write_bytes(path.read_bytes() + preserved)
    original = path.read_bytes()
    assert evolve_client.ack_alerts_by_kind(tmp_path, "wechat_window", alert_ids=[]) == 0
    assert path.read_bytes() == original
    assert evolve_client.ack_alerts_by_kind(tmp_path, "wechat_window", alert_ids=[alert["id"]]) == 1
    assert path.read_bytes().endswith(preserved)
    assert evolve_client.ack_alerts_by_kind(tmp_path, "wechat_window") == 2


def test_wechat_late_emit_compensation_survives_earlier_ack_completion(tmp_path, monkeypatch):
    import alwayson
    import evolve_client

    monkeypatch.setattr(alwayson.xc, "xiaor_home", lambda: tmp_path)
    monkeypatch.setattr(alwayson, "_quiet_now", lambda: False)
    db = sqlite3.connect(":memory:")
    alwayson.initialize(db)
    # First ACK has already read the file before the append. Its SQLite cleanup is still pending.
    alert_id = evolve_client.new_alert_id()
    ids = {alert_id: "old"}
    with db:
        early = alwayson._stage_window_ack(db, ids)
    ack = evolve_client.ack_alerts_by_kind

    def interleave(*args, **kwargs):
        matched = ack(*args, **kwargs)
        evolve_client.emit_alert(tmp_path, "warning", "wechat_window", "late", "old", alert_id=alert_id)
        with db:
            retry = alwayson._stage_window_ack(db, ids)
        monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
        alwayson._try_ack_window_alerts(db, retry)
        return matched

    monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", interleave)
    assert alwayson._try_ack_window_alerts(db, early)
    assert alert_id in json.loads(alwayson._setting_get(db, "wechat_window_ack_pending_ids"))
    monkeypatch.setattr(evolve_client, "ack_alerts_by_kind", ack)
    alwayson.flush_pending(db)
    assert not alwayson._setting_get(db, "wechat_window_ack_pending_ids")
    assert evolve_client.unread_alert_count(tmp_path) == 0
    db.close()


def test_agy_task_removes_blanket_60_tool_cap_and_dream_nightly_policy():
    repo_root = Path(__file__).resolve().parents[1]
    agy_src = (repo_root / "xiaor-cluster/control-plane/agy-task").read_text(encoding="utf-8")
    assert "if tool_total > 60:" not in agy_src
    assert "单回合工具调用超限" not in agy_src
    # Verify actual guard behavior, including calls after the old limit.
    agy = load_script("control-plane/agy-task")
    trace = agy._ToolTrace(max_repeat=5)
    for i in range(61):
        assert trace.record("read_file", {"path": str(i)}, "DONE", i) is None
    for i in range(4):
        assert trace.record("read_file", {"path": "same"}, "DONE", i + 61) is None
    assert trace.record("read_file", {"path": "same"}, "DONE", 65)[0] == "loop"
    errors = agy._ToolTrace(max_repeat=5)
    for i in range(5):
        assert errors.record("read_file", {"path": str(i)}, "ERROR", i) is None
    assert errors.record("read_file", {"path": "5"}, "ERROR", 5)[0] == "loop"
    assert "_has_text_loop(text_acc)" in agy_src

    dream_src = (repo_root / "xiaor-cluster/control-plane/dream-nightly").read_text(encoding="utf-8")
    assert "timeout=300" in dream_src
    assert "并记录复核结果" not in dream_src
