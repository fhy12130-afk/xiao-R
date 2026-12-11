"""Control-plane regression tests. Use private worker homes, databases and fake services."""

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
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


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    for key in ("HOME", "AGENTS", "XIAOR_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XIAOR_CONFIG", str(tmp_path / "xiaor.yaml"))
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
        [sys.executable, PLANE / "agentctl", *args], capture_output=True, text=True, timeout=15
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


def test_world_state_reports_probe_errors(monkeypatch):
    world = load_script("control-plane/world-state")
    monkeypatch.setitem(sys.modules, "router_core", SimpleNamespace(systems=lambda: []))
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
    Path(agy.STATE).mkdir(parents=True)
    first = agy.set_cooldown("long", "Resets in 3h")
    assert ctl._agy_set_cooldown("short", "")["until"] == first["until"]
    assert agy.set_cooldown("short", "Resets in 5m")["until"] == first["until"]
    cutoff = time.time() - 5
    write_json(Path(agy.COOLDOWN_FILE), {"until": cutoff})
    for delta in (-5, -4, -3, 1):
        agy.append_usage({"ts": cutoff + delta, "status": "error"})
    assert agy.recent_batch_errors(cutoff) == ctl._agy_recent_consec_errors() == 1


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
            env=env,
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
    result = subprocess.run(["bash", wnew, "sample", "codex"], env=env, capture_output=True)
    assert result.returncode != 0
    assert not (tmp_path / "workers/sample").exists()
    args = (tmp_path / "git-args").read_text().splitlines()
    assert "-b" in args and "-B" not in args
    existing = tmp_path / "workers" / "sample"
    existing.mkdir()
    (existing / "kept").touch()
    assert subprocess.run(["bash", wnew, "sample", "codex"], env=env, capture_output=True).returncode
    assert (existing / "kept").exists()


@pytest.fixture
def router_db(tmp_path, monkeypatch):
    import router_core as core

    monkeypatch.setattr(core, "STATE", tmp_path / "state")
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
    item = dict(id=choice, event=event, title="t", facts="f", advice="a", question="q", owner="worker")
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
    response = dict(verdict="resolved", source="board", quote="任意伪造的引文", reason="有完成记录")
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


def test_briefing_offline_can_retry(router_db, tmp_path, monkeypatch):
    import patrol

    cfg = {"channels": {"wechat_enabled": True}, "patrol": {"enabled": True, "update_summary_md": False}}
    monkeypatch.setattr(patrol, "_state_dir", lambda cfg: tmp_path)
    monkeypatch.setattr(patrol, "_collect_briefing_snapshot", lambda *args: {})
    data = dict(headline="headline", wechat_text="msg", board_line="line", summary_md="summary")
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
    result = subprocess.run(["bash", PLANE / "wrun", worker.name, "status"], capture_output=True, text=True)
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
        f"--setenv=XIAOR_HOME={tmp_path}", f"--setenv=AGENTS={tmp_path}", f"--setenv=XIAOR_CONFIG={config}"
    }.issubset(argv[:argv.index("_run")])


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
        input="branch", capture_output=True, text=True, timeout=10,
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
            input="---\nname: managed\n---\nEdited", text=True, capture_output=True,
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

    def fake_remediate(_cfg, prompt, schema):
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

