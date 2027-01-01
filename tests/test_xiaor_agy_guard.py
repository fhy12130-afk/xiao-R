"""Offline concurrency and accounting tests using both real entry points."""
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

PLANE = Path(__file__).resolve().parents[1] / "xiaor-cluster/control-plane"
SPEC = importlib.util.spec_from_file_location("guard_under_test", PLANE / "xiaor_agy_guard.py")
guard = importlib.util.module_from_spec(SPEC)
with patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith(("AGY_", "CODEX_TASK_"))}, clear=True):
    SPEC.loader.exec_module(guard)

AGY = [sys.executable, str(PLANE / "agy-task"), "--model", "gemini-test"]
CTL = [sys.executable, str(PLANE / "agentctl"), "send", "demo", "--model", "gemini-test"]


@pytest.fixture
def state(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("AGY_", "CODEX_TASK_")):
            monkeypatch.delenv(key)
    for key, value in {
        "HOME": str(tmp_path), "XIAOR_HOME": str(tmp_path),
        "AGY_TASK_STATE": str(tmp_path / ".local/state/agy-task"),
        "CODEX_TASK_STATE": str(tmp_path / ".local/state/codex-task"),
        "AGY_QUOTA_GUARD_DISABLE": "1", "OPENCODE_DISABLE": "1",
        "AGY_ALLOW_TEST_PACING": "1", "AGY_BATCH_PACING_SEC": "0",
    }.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / ".local/state/agy-task"
    root.mkdir(mode=0o700, parents=True)
    return root


@pytest.fixture
def commands(state, tmp_path):
    worker = tmp_path / "workers/demo"
    (worker / "tree").mkdir(parents=True)
    (worker / "ctx/claude").mkdir(parents=True)
    (worker / "worker.env").touch()
    opt_bin = tmp_path / "opt/bin"
    opt_bin.mkdir(parents=True)
    # A rejected agentctl request still uses its normal fallback. Keep that offline too.
    (opt_bin / "claude").write_text("#!/bin/sh\nexit 75\n")
    (opt_bin / "claude").chmod(0o755)
    fake = opt_bin / "agy"
    fake.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
if sys.argv[1] == 'usage':
    (Path.home() / 'probe').touch()
    print(json.dumps({'command': {'data': {'groups': [{'buckets': [
        {'id': 'gemini-weekly', 'remaining_fraction': float(os.getenv('FAKE_WEEKLY', '0.85'))}
    ]}]}}}))
    sys.exit(0)
with (Path.home() / 'starts').open('a') as f:
    print(time.time(), file=f)
deadline = time.time() + 10
while (Path.home() / 'hold').exists() and time.time() < deadline:
    time.sleep(.02)
result = ({'status': 'ERROR', 'error': 'offline failure'} if os.getenv('FAKE_AGY_ERROR')
          else {'status': 'SUCCESS', 'response': 'ok', 'usage': {'total_tokens': 123}})
print(json.dumps({'event': 'result', 'result': result}))
""")
    fake.chmod(0o755)
    # Adversarial CWD/PYTHONPATH must never replace the two sibling modules.
    for module in ("xiaor_agy_guard.py", "xiaor_tunables.py"):
        (tmp_path / module).write_text("raise AssertionError('imported from cwd')")
    return {"env": {**os.environ, "PYTHONPATH": str(tmp_path)}, "cwd": tmp_path, "text": True}


@pytest.fixture
def wrapped_agy(commands, tmp_path):
    """Run the real wrapper, including the command string evaluated by sg's shell."""
    tools = tmp_path / "opt/bin"
    (tools / "agy").write_bytes((PLANE / "agy").read_bytes())
    (tools / "id").write_text('#!/bin/sh\necho "$TEST_GROUP"\n')
    (tools / "sg").write_text("""#!/bin/sh
[ "$1" = codexnet ] && [ "$2" = -c ] && [ "$#" = 3 ] || exit 2
printf '%s' "$3" > "$HOME/sg-command"
exec /bin/sh -c "$3"
""")
    binary = tmp_path / "opt/agy/agy"
    binary.parent.mkdir()
    binary.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
got = {"args": sys.argv[1:], "stdin": sys.stdin.read()}
for key in ("AGY_PROMPT_FILE", "AGY_PROMPT_NDJSON_FILE"):
    if os.environ.get(key):
        p = Path(os.environ[key])
        got[key] = [str(p), p.stat().st_mode & 0o777, p.read_text()]
(Path.home() / "received").write_text(json.dumps(got))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok",
                                               "structured_output": {"verdict": "pass"}}}))
""")
    for exe in (binary, tools / "id", tools / "sg"):
        exe.chmod(0o755)
    scratch = tmp_path / "tmp ' $(touch injected)"
    scratch.mkdir()
    commands["env"].update(TEST_GROUP="other", TMPDIR=str(scratch), PATH=f"{tools}:{os.environ['PATH']}")
    return tools / "agy"


@pytest.mark.parametrize("cmd", [AGY, CTL])
@pytest.mark.parametrize("group", ["codexnet", "other"])
def test_large_prompt_through_wrapper_and_private_file_cleanup(commands, tmp_path, wrapped_agy, cmd, group):
    commands["env"].update(TEST_GROUP=group, AGY_TASK_MAX_5H="0")
    prompt = "用户原文 ' \" \\ $(touch injected)\n" * 6000 + "\n"
    assert len(prompt.encode()) > 150 * 1024
    if cmd == AGY:
        schema = tmp_path / "schema ' $(touch injected).json"
        schema.write_text('{"type":"object"}')
        args = ["--schema", str(schema), "--no-tools"]
    else:
        (tmp_path / "workers/demo/ctx/claude/CLAUDE.md").write_text("worker rules")
        args = []
    proc = subprocess.run([*cmd, *args], **commands, input=prompt, capture_output=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    got = json.loads((tmp_path / "received").read_text())
    argv = got["args"]
    assert argv[:2] == ["--input-format", "stream-json"] and "-p" not in argv
    assert "用户原文" not in str(argv)
    plain, plain_mode, content = got["AGY_PROMPT_FILE"]
    ndjson, stream_mode, line = got["AGY_PROMPT_NDJSON_FILE"]
    assert plain_mode == stream_mode == 0o600
    assert not Path(plain).exists() and not Path(ndjson).exists()
    assert content.endswith(prompt)
    if cmd == AGY:
        assert "Router actions" in content and argv[argv.index("--json-schema") + 1] == str(schema)
        assert json.loads(proc.stdout)["data"]["verdict"] == "pass"
    else:
        assert "worker rules" in content
    assert got["stdin"] == line and line.endswith("\n") and line.count("\n") == 1
    assert json.loads(line) == {"event": "user", "message": {"role": "user", "content": content}}
    sg = tmp_path / "sg-command"
    assert sg.exists() == (group != "codexnet")
    if sg.exists():
        assert "用户原文" not in sg.read_text() and '< "$AGY_PROMPT_NDJSON_FILE"' in sg.read_text()
    assert not (tmp_path / "injected").exists()


@pytest.mark.parametrize("group", ["codexnet", "other"])
@pytest.mark.parametrize("size", [98304, 98305, 180000])
def test_wrapper_legacy_threshold_in_bytes(commands, tmp_path, wrapped_agy, group, size):
    path = tmp_path / "plain ' $(touch injected)"
    content = "测" * (size // 3) + "x" * (size % 3)
    path.write_text(content)
    commands["env"].update(TEST_GROUP=group, AGY_PROMPT_FILE=str(path))
    args = ["--output-format=stream-json", "--json-schema", "' $(touch injected) '\n"]
    subprocess.run([wrapped_agy, *args], **commands, input="", capture_output=True, timeout=5, check=True)
    got = json.loads((tmp_path / "received").read_text())
    if size <= 98304:
        assert got["args"] == ["-p", content, *args] and got["stdin"] == ""
    else:
        assert got["args"] == ["--input-format", "stream-json", *args]
        assert got["stdin"].count("\n") == 1
        assert json.loads(got["stdin"]) == {"event": "user", "message": {"role": "user", "content": content}}
    assert not (tmp_path / "injected").exists()


def test_wrapper_respects_meta_commands_and_explicit_input(commands, tmp_path, wrapped_agy):
    settings = tmp_path / "agy-plan-settings.json"
    settings.write_text("{}")
    plain, stream = tmp_path / "plain", tmp_path / "input"
    plain.write_text("legacy")
    stream.write_text('{"event":"user","message":{"role":"user","content":"preferred"}}\n')
    commands["env"].update(AGY_PROMPT_FILE=str(plain), AGY_PROMPT_NDJSON_FILE=str(stream))

    def received(*args):
        subprocess.run([wrapped_agy, *args], **commands, input="caller", capture_output=True, timeout=5, check=True)
        got = json.loads((tmp_path / "received").read_text())
        return got["args"], got["stdin"]

    for arg in ("--version", "-v", "--help", "-h", "auth", "login", "logout", "usage", "models"):
        assert received(arg) == ([arg], "caller")
    output = ["--output-format", "stream-json"]
    defaults = ["--settings", str(settings)]
    for flag in (["--input-format", "text"], ["--input-format=stream-json"], ["-p", "x"],
                 ["--print", "x"], ["--prompt=x"]):
        assert received(*output, *flag) == ([*defaults, *output, *flag], "caller")
    assert received(*output) == (["--input-format", "stream-json", *defaults, *output], stream.read_text())
    assert received("--output-format=text") == (["-p", "legacy", *defaults, "--output-format=text"], "caller")


def wait_until(check):
    deadline = time.monotonic() + 5
    while not check():
        if time.monotonic() > deadline:
            pytest.fail("timed out waiting for the fake process")
        time.sleep(.02)


def wait_for_running(state, count=1):
    # The child can write starts before Popen returns. The parent publishes
    # running only after writing the batch timestamp and registering the PID.
    ledger = state / "inflight.json"
    wait_until(lambda: ledger.exists() and sum(
        entry.get("phase") == "running" for entry in json.loads(ledger.read_bytes()).values()
    ) == count)


def start(cmd, commands):
    p = subprocess.Popen(cmd, **commands, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdin.write("offline")
    p.stdin.close()
    p.stdin = None
    return p


def usage(state):
    return guard.read_usage_records(state / "usage.jsonl")


def test_both_entry_points_compete_for_last_slot(state, commands, tmp_path):
    commands["env"]["AGY_TASK_MAX_5H"] = "1"
    hold = tmp_path / "hold"
    hold.touch()
    processes = [start(cmd, commands) for cmd in (AGY, CTL)]
    try:
        wait_until(lambda: any(p.poll() is not None for p in processes))
        assert sum(p.poll() is None for p in processes) == 1
        stats, _ = guard.status(state)
        assert stats["inflight_by_lane"]["batch"] == 1
        assert stats["aggregate_5h"] == 0
        assert [r["status"] for r in usage(state)] == ["rate_limited"]
    finally:
        hold.unlink()
        for p in processes:
            p.communicate(timeout=10)
    assert len((tmp_path / "starts").read_text().splitlines()) == 1
    assert sum(p.returncode == 0 for p in processes) == 1
    assert [r["status"] for r in usage(state)] == ["rate_limited", "ok"]
    assert json.loads((state / "inflight.json").read_text()) == {}


def test_batch_pacing_without_serial_execution_lock(state, commands, tmp_path):
    commands["env"]["AGY_BATCH_PACING_SEC"] = "1"
    hold = tmp_path / "hold"
    hold.touch()
    starts = tmp_path / "starts"
    procs = [start(AGY, commands)]
    try:
        wait_until(starts.exists)
        wait_until((state / ".last-batch-ts").exists)
        wait_for_running(state)
        t0 = float((state / ".last-batch-ts").read_text())
        procs.append(start(CTL, commands))
        wait_until(lambda: len(starts.read_text().splitlines()) == 2)
        wait_for_running(state, count=2)
        assert float((state / ".last-batch-ts").read_text()) - t0 >= 1
        assert guard.status(state)[0]["inflight_by_lane"]["batch"] == 2
        assert not (state / ".lock").exists()
    finally:
        hold.unlink()
        for p in procs:
            _, errors = p.communicate(timeout=10)
            assert p.returncode == 0, errors
    assert guard.status(state)[0]["aggregate_5h"] == 2


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_sigterm_releases_reservation_and_records_once(state, tmp_path, commands, cmd):
    (tmp_path / "hold").touch()
    proc = start(cmd, commands)
    try:
        wait_until((tmp_path / "starts").exists)
        wait_for_running(state)
        proc.terminate()
        proc.communicate(timeout=7)
        assert proc.returncode == 143
        assert json.loads((state / "inflight.json").read_text()) == {}
        assert [r["status"] for r in usage(state)] == ["interrupted"]
    finally:
        (tmp_path / "hold").unlink()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_launch_exception_releases_and_accounts(state, commands, tmp_path, cmd):
    (tmp_path / "opt/bin/agy").unlink()
    result = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert result.returncode != 0
    assert json.loads((state / "inflight.json").read_text()) == {}
    assert [r["status"] for r in usage(state)] == ["error"]
    assert not (state / ".last-batch-ts").exists()


@pytest.mark.parametrize(("flag", "status"), [
    ("--interrupt-file", "interrupted"), ("--force-interrupt-file", "force_interrupted"),
])
def test_interrupt_while_waiting_for_admission_never_launches(state, commands, tmp_path, flag, status):
    signal_file = tmp_path / "interject"
    with guard.tunables.file_lock(state / ".admit.lock"):
        proc = start([*AGY, flag, str(signal_file), "--timeout", "6"], commands)
        # This lock is created after the outer interrupt check. Keep the
        # admission lock held until the signal is visible.
        wait_until((state / ".batch-launch.lock").exists)
        signal_file.write_text("new")
    out, err = proc.communicate(timeout=5)
    result = json.loads(out)
    assert proc.returncode == 1 and result["status"] == status, err
    assert result["preflight"] is True and result["had_side_effect_tool"] is False
    assert not (tmp_path / "starts").exists() and not (state / ".last-batch-ts").exists()
    assert not (state / "inflight.json").exists() and not usage(state)


def test_interrupt_during_reservation_cancels_without_charging(state, monkeypatch):
    published = False
    write = guard.tunables.atomic_json

    def publish(path, data):
        nonlocal published
        write(path, data)
        if Path(path).name == "inflight.json" and data:
            published = True

    monkeypatch.setattr(guard.tunables, "atomic_json", publish)
    with guard.admit(state, "batch", "gemini-test", "offline", "fast", "/unused",
                     interrupt=lambda: ("force_interrupted", "stop") if published else None,
                     launch=lambda: pytest.fail("started despite cancellation")) as ticket:
        assert ticket.status == "force_interrupted" and not ticket.launched and not ticket.token
    assert not usage(state) and not (state / ".last-batch-ts").exists()
    assert json.loads((state / "inflight.json").read_text()) == {}


def test_launch_crossing_deadline_is_stopped_and_charged(state):
    deadline = time.monotonic() + 0.3

    def launch():
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
        time.sleep(max(0, deadline - time.monotonic()) + .02)
        return child

    with guard.admit(state, "batch", "gemini-test", "offline", "fast", "/unused",
                     launch=launch, deadline=deadline) as ticket:
        assert ticket.launched and ticket.status == "timeout"
        assert ticket.process.poll() is not None
    assert [r["status"] for r in usage(state)] == ["timeout"]
    assert (state / ".last-batch-ts").exists()


def test_weekly_guard_shared_and_only_one_probe(state, commands, tmp_path):
    commands["env"].pop("AGY_QUOTA_GUARD_DISABLE")
    commands["env"]["FAKE_WEEKLY"] = "0.005"
    for cmd in (CTL, AGY):
        (tmp_path / "probe").unlink(missing_ok=True)
        result = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=5, check=False)
        assert result.returncode != 0
        assert (tmp_path / "probe").exists() is (cmd == CTL)
        assert not (tmp_path / "starts").exists()
    assert [r["status"] for r in usage(state)] == ["quota_low", "quota_low"]
    assert guard.status(state)[0]["aggregate_24h"] == 0


def admission(state, lane="batch"):
    return guard.admit(state, lane, "gemini-test", "offline", "fast", "/unused")


def limits(monkeypatch, cap5=1, capd=2):
    for suffix in ("", "_INTERACTIVE", "_SELFTASK", "_XIAOR_BG"):
        monkeypatch.setenv("AGY_TASK_MAX_5H" + suffix, str(cap5))
        monkeypatch.setenv("AGY_TASK_MAX_DAY" + suffix, str(capd))


def test_each_lane_has_independent_caps_and_live_tokens(state, monkeypatch):
    limits(monkeypatch)
    for lane in guard.LANES:
        with admission(state, lane) as ticket:
            assert not ticket.status
            with admission(state, lane) as denied:
                assert denied.status == "rate_limited"
                assert lane in denied.message
            ticket.record["status"] = "ok"
    stats, _ = guard.status(state)
    assert stats["aggregate_5h"] == stats["aggregate_max_5h"] == 4
    assert stats["aggregate_24h"] == 4 and stats["aggregate_max_day"] == 8
    assert stats["inflight_by_lane"] == dict.fromkeys(guard.LANES, 0)
    for lane in guard.LANES:
        with admission(state, lane) as denied:
            assert denied.status == "rate_limited"


@pytest.mark.parametrize(("age", "count", "expected"), [(0, 3, "5h 4/4"), (20000, 7, "24h 8/8")])
def test_aggregate_includes_other_lane_inflight_after_downgrade(state, monkeypatch, age, count, expected):
    # Existing workers may have spent more than the newly reduced budget.
    for _ in range(count):
        guard.append_usage(state / "usage.jsonl", {"ts": time.time() - age, "status": "ok"})
    with admission(state, "interactive") as active:
        assert active.token
        limits(monkeypatch)
        with admission(state, "selftask") as denied:
            assert denied.status == "rate_limited"
            assert "aggregate" in denied.message and expected in denied.message


def test_counts_legacy_opencode_skipped_and_daily_limits(state, monkeypatch):
    limits(monkeypatch, cap5=1, capd=1)
    now = time.time()
    records = [{"ts": now, "status": s} for s in guard.SKIP_STATUSES]
    records += [{"ts": now, "status": "error", "engine": "opencode"},
                {"ts": now - 20000, "status": "ok"},
                {"ts": now - 90000, "status": "ok", "lane": "interactive"}]
    (state / "usage.jsonl").write_text("bad line\n" + "".join(json.dumps(r) + "\n" for r in records))
    (state / "usage.jsonl").chmod(0o600)
    stats, _ = guard.status(state)
    assert stats["last_5h"] == stats["aggregate_5h"] == 0
    assert stats["last_24h"] == stats["aggregate_24h"] == 1
    assert guard.recent_batch_errors(records, 0) == 0
    with admission(state) as denied:
        assert denied.status == "rate_limited" and "24h 1/1" in denied.message


def test_stale_pid_and_reused_identity_but_keep_long_running(state, monkeypatch):
    now = time.time()
    live = {"ts": now - 7200, "pid": os.getpid(), "lane": "batch", "starttime": 123}
    entries = {"live": live, "dead": {**live, "pid": 2**32}, "reused": {**live, "starttime": 321}}
    monkeypatch.setattr(guard, "_proc_starttime", lambda pid: 123 if pid == os.getpid() else None)
    guard.tunables.atomic_json(state / "inflight.json", entries)
    stats, _ = guard.status(state)
    assert stats["inflight_by_lane"]["batch"] == 1
    assert json.loads((state / "inflight.json").read_text()) == {"live": live}
    # No Linux /proc available. Probe the process itself before using the long TTL.
    monkeypatch.setattr(guard, "_proc_starttime", lambda pid: None)
    assert guard._alive(live, now)
    assert not guard._alive({**live, "ts": now - 86401}, now)


def test_proc_stat_with_spaces_and_parentheses_in_comm(monkeypatch):
    fields = ["R", *(["0"] * 18), "98341", "0"]
    monkeypatch.setattr(Path, "read_bytes", lambda _: ("42 (job ) child) " + " ".join(fields)).encode())
    assert guard._proc_starttime(42) == 98341


def test_legacy_lock_modes_and_pacing_file(state):
    for name in ("usage.jsonl.lock", "cooldown.json.lock"):
        lock = state / name
        lock.touch()
        lock.chmod(0o644)
    (state / ".last-batch-ts").write_text("")
    (state / ".last-batch-ts").chmod(0o600)
    with admission(state) as ticket:
        assert ticket.token
        ticket.record["status"] = "ok"
    assert usage(state)[0]["status"] == "ok"
    guard.set_cooldown(state / "cooldown.json", "gemini-test", "Resets in 2m")
    with admission(state) as denied:
        assert denied.status == "cooldown"


def test_batch_pacing_wait_rechecks_quota_without_blocking_other_lanes(state, monkeypatch):
    monkeypatch.setenv("AGY_BATCH_PACING_SEC", "10")
    guard.tunables.atomic_json(state / ".last-batch-ts", time.time())
    guard.append_usage(state / "usage.jsonl", {"ts": time.time(), "status": "ok"})

    def on_wait(_seconds):
        with admission(state, "interactive") as other:
            assert other.token
            other.record["status"] = "ok"
        monkeypatch.setenv("AGY_TASK_MAX_5H", "1")

    monkeypatch.setattr(guard.time, "sleep", on_wait)
    with admission(state) as ticket:
        assert ticket.status == "rate_limited"
    assert [r.get("lane") for r in usage(state)] == [None, "interactive"]


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_private_state_created_under_group_umask(state, commands, cmd):
    state.rmdir()
    commands["env"].update(AGY_TASK_LOCK_ENABLED="1", AGY_LOCK_ENABLED="1")
    result = subprocess.run(cmd, **commands, input="offline", capture_output=True,
                            timeout=5, check=False, umask=0o002)
    assert result.returncode == 0, result.stderr
    assert state.stat().st_mode & 0o777 == 0o700
    for name in (".lock", ".admit.lock", ".batch-launch.lock", "usage.jsonl.lock",
                 "usage.jsonl", "inflight.json", ".last-batch-ts"):
        assert (state / name).stat().st_mode & 0o777 == 0o600
    for path in (state / "runs").rglob("*"):
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_existing_insecure_state_rejected_without_chmod(state, commands, tmp_path, cmd):
    for path, mode in ((state, 0o775), (state / ".admit.lock", 0o664), (state / "usage.jsonl", 0o664)):
        if path != state:
            path.touch()
        path.chmod(mode)
        try:
            result = subprocess.run(cmd, **commands, input="offline", capture_output=True,
                                    timeout=5, check=False)
            assert result.returncode != 0
            assert not (tmp_path / "starts").exists()
            assert path.stat().st_mode & 0o777 == mode
        finally:
            path.chmod(0o700 if path == state else 0o600)


@pytest.mark.parametrize("name", [
    ".admit.lock", ".batch-launch.lock", "usage.jsonl", "inflight.json", ".last-batch-ts",
    "usage.jsonl.lock", "cooldown.json.lock", "cooldown.json", "quota.json", "quota.json.lock",
])
def test_fifo_fails_promptly_and_releases_admission_lock(state, commands, tmp_path, name):
    pipe = state / name
    os.mkfifo(pipe, mode=0o600)
    commands["env"].pop("AGY_QUOTA_GUARD_DISABLE")
    # Confirm that the failing syscall actually targeted this FIFO, and that
    # every open was nonblocking. An unrelated quota/network error cannot pass.
    trace = """
import os, runpy, sys
from pathlib import Path
real_open = os.open
name = sys.argv[1]
def observed(path, flags, *args, **kwargs):
    if Path(path).name == name:
        assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW and flags & os.O_CLOEXEC
        assert os.path.samestat(os.stat(path, dir_fd=kwargs.get("dir_fd")), (Path(os.environ["AGY_TASK_STATE"]) / name).stat())
        print("opened FIFO " + name, file=sys.stderr)
    return real_open(path, flags, *args, **kwargs)
os.open = observed
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    cmd = [sys.executable, "-c", trace, name, *AGY[1:]]
    result = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=4, check=False)
    assert result.returncode != 0 and pipe.is_fifo()
    assert "opened FIFO " + name in result.stderr
    assert "状态文件或执行失败" in result.stderr and "quota_low" not in result.stdout
    if name not in ("quota.json", "quota.json.lock"):
        assert json.loads((state / "quota.json").read_bytes())["gemini_weekly_fraction"] == 0.85
    assert not (tmp_path / "starts").exists()
    pipe.unlink()
    retry = subprocess.run([*AGY, "--status", "--cached-only"], **commands, input="offline",
                           capture_output=True, timeout=4, check=False)
    assert retry.returncode == 0, retry.stderr
    assert json.loads(retry.stdout)["inflight_by_lane"]["batch"] == 0
    retry = subprocess.run(AGY, **commands, input="offline", capture_output=True, timeout=4, check=False)
    assert retry.returncode == 0 and (tmp_path / "starts").exists(), retry.stderr


@pytest.mark.parametrize("name", ["usage.jsonl", "usage.jsonl.lock"])
def test_fifo_at_append_after_launch_retains_recoverable_charge(state, commands, tmp_path, name):
    hold = tmp_path / "hold"
    hold.touch()
    proc = start(CTL, commands)
    try:
        wait_until((tmp_path / "starts").exists)
        wait_for_running(state)
        (state / name).unlink()
        os.mkfifo(state / name, mode=0o600)
        hold.unlink()
        proc.communicate(timeout=4)
        assert proc.returncode != 0
        ledger = state / "inflight.json"
        (token, item), = json.loads(ledger.read_text()).items()
        assert item["pending"]["admission_id"] == token
        assert item["pending"]["status"] == "ok"
        (state / name).unlink()
        for _ in range(2):
            stats, _records = guard.status(state)
            assert stats["last_5h"] == stats["aggregate_24h"] == 1
            assert stats["inflight_by_lane"]["batch"] == stats["pending_usage_count"] == 0
            assert [r["admission_id"] for r in usage(state)] == [token]
        assert json.loads(ledger.read_text()) == {}
    finally:
        hold.unlink(missing_ok=True)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize(("first", "second"), [(AGY, CTL), (CTL, AGY)])
def test_slow_popen_does_not_consume_pacing_interval(state, commands, tmp_path, first, second):
    # A delayed Popen lets us observe both locks and the timestamp, without relying
    # on how fast the fake child itself imports Python or writes its first line.
    commands["env"]["AGY_BATCH_PACING_SEC"] = "1"
    wrapper = """
import runpy, subprocess, sys, time
from pathlib import Path
original = subprocess.Popen
def delayed(*args, **kwargs):
    Path("enter").touch()
    deadline = time.monotonic() + 5
    while Path("slow").exists() and time.monotonic() < deadline:
        time.sleep(.01)
    proc = original(*args, **kwargs)
    Path("returned").write_text(str(time.time()))
    return proc
subprocess.Popen = delayed
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    slow = tmp_path / "slow"
    slow.touch()
    timestamp = state / ".last-batch-ts"
    procs = [start([sys.executable, "-c", wrapper, *first[1:]], commands)]
    try:
        wait_until((tmp_path / "enter").exists)
        assert not timestamp.exists()
        status = subprocess.run([*AGY, "--status", "--cached-only"], **commands,
                                input="", capture_output=True, timeout=3, check=True)
        assert json.loads(status.stdout)["inflight_by_lane"]["batch"] == 1
        procs.append(start(second, commands))
        time.sleep(.3)
        assert not timestamp.exists()
        assert not (tmp_path / "starts").exists()
    finally:
        slow.unlink()
        for p in procs:
            _, errors = p.communicate(timeout=8)
            assert p.returncode == 0, errors
    assert len((tmp_path / "starts").read_text().splitlines()) == 2
    assert float(timestamp.read_text()) >= float((tmp_path / "returned").read_text()) + 1


def test_batch_default_allows_120_recent_starts_but_blocks_121st(state):
    recent = json.dumps({"ts": time.time(), "status": "ok", "lane": "batch"}) + "\n"
    usage = state / "usage.jsonl"
    usage.write_text(recent * 119)
    usage.chmod(0o600)
    with admission(state) as accepted:
        assert accepted.token and not accepted.status
        accepted.record["status"] = "ok"
    with admission(state) as denied:
        assert denied.status == "rate_limited" and not denied.token
        assert denied.message == "本地配额上限（batch）：5h 120/不限，24h 120/120"
    stats, _ = guard.status(state)
    assert stats["aggregate_max_5h"] == 0 and stats["aggregate_max_day"] == 650


@pytest.mark.parametrize("lane", guard.LANES)
def test_one_unlimited_lane_removes_only_aggregate_and_lane_5h_caps(state, monkeypatch, lane):
    limits(monkeypatch, cap5=1, capd=4)
    suffix = "" if lane == "batch" else "_" + lane.upper().replace("-", "_")
    monkeypatch.setenv("AGY_TASK_MAX_5H" + suffix, "0")
    for _ in range(4):
        with admission(state, lane) as accepted:
            assert accepted.token and not accepted.status
            accepted.record["status"] = "ok"
    with admission(state, lane) as denied:
        assert denied.status == "rate_limited" and "5h 4/不限，24h 4/4" in denied.message
    other_lane = "interactive" if lane == "batch" else "batch"
    with admission(state, other_lane) as other:
        assert other.token and not other.status
        other.record["status"] = "ok"
    with admission(state, other_lane) as denied:
        assert denied.status == "rate_limited" and "5h 1/1，24h 1/4" in denied.message
    stats, _ = guard.status(state)
    assert stats["aggregate_max_5h"] == 0 and stats["aggregate_max_day"] == 16

    # Tightening daily limits still blocks other lanes at the new aggregate cap.
    limits(monkeypatch, cap5=0, capd=1)
    unused = next(item for item in guard.LANES if item not in (lane, other_lane))
    with admission(state, unused) as denied:
        assert denied.status == "rate_limited" and "（aggregate）：5h 5/不限，24h 5/4" in denied.message


def test_post_launch_timestamp_failure_stops_child_and_releases_token(state, monkeypatch):
    write = guard.tunables.atomic_json
    children = []

    def reject_timestamp(path, item):
        if path.name == ".last-batch-ts":
            raise OSError("disk full")
        return write(path, item)

    def launch():
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
        children.append(child)
        return child

    monkeypatch.setattr(guard.tunables, "atomic_json", reject_timestamp)
    try:
        with pytest.raises(OSError, match="disk full"), guard.admit(
            state, "batch", "gemini-test", "offline", "fast", "/unused", launch=launch,
        ):
            pytest.fail("must not hand off a process with a failed timestamp update")
        assert children[0].poll() is not None
        assert not (state / ".last-batch-ts").exists()
        assert json.loads((state / "inflight.json").read_text()) == {}
        assert [r["status"] for r in usage(state)] == ["error"]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


@pytest.mark.parametrize("cmd", [AGY, CTL])
@pytest.mark.parametrize("name", ["usage.jsonl", "usage.jsonl.lock", "cooldown.json.lock"])
@pytest.mark.parametrize("mode", [0o664, 0o400])
def test_accounting_permissions_fail_before_launch(state, commands, tmp_path, name, mode, cmd):
    path = state / name
    path.touch()
    path.chmod(mode)
    result = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert result.returncode != 0
    assert path.stat().st_mode & 0o777 == mode
    assert not (tmp_path / "starts").exists()
    assert not (state / "inflight.json").exists()
    assert not (state / ".last-batch-ts").exists()
    path.chmod(0o600)
    retry = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert retry.returncode == 0, retry.stderr
    assert [r["status"] for r in usage(state)] == ["ok"]


@pytest.mark.parametrize("fault", ["before", "after", "short"])
def test_pending_is_charged_until_replayed_once(state, monkeypatch, fault):
    limits(monkeypatch)
    ledger = state / "inflight.json"
    append = guard.append_usage

    def fail(path, rec, *, deadline=None):
        if fault == "after":
            append(path, rec)
        elif fault == "short":
            with path.open("ab") as f:
                f.write(b'{"incomplete":')
        raise OSError("test disk fault")

    with monkeypatch.context() as m:
        m.setattr(guard, "append_usage", fail)
        with pytest.raises(OSError, match="test disk fault"), admission(state, "selftask") as ticket:
            ticket.record.update(status="ok", usage={"total_tokens": 456})
        pending = json.loads(ledger.read_bytes())[ticket.token]["pending"]
        assert pending["admission_id"] == ticket.token
        assert pending["usage"]["total_tokens"] == 456
        for _ in range(2):
            stats, records = guard.status(state)
            assert stats["pending_usage_count"] == int(fault != "after")
            assert stats["selftask_5h"] == stats["aggregate_5h"] == stats["aggregate_24h"] == 1
            assert stats["inflight_by_lane"]["selftask"] == 0
            assert records == [pending]
            with admission(state, "selftask") as denied:
                assert denied.status == "rate_limited"
    for _ in range(2):
        stats, records = guard.status(state)
        assert stats["pending_usage_count"] == 0
        assert records == usage(state) == [pending]
        assert json.loads(ledger.read_bytes()) == {}


@pytest.mark.parametrize("suffix", [b"", b"\n", b'\n{"partial":'])
def test_append_separates_unterminated_legacy_usage(state, suffix):
    path = state / "usage.jsonl"
    now = time.time()
    first = {"ts": now, "status": "ok"}
    second = {"ts": now, "status": "ok", "lane": "selftask"}
    raw = json.dumps(first).encode() + suffix
    path.write_bytes(raw)
    path.chmod(0o600)
    guard.append_usage(path, second)
    assert path.read_bytes() == raw.rstrip(b"\n") + b"\n" + json.dumps(second).encode() + b"\n"
    assert usage(state) == [first, second]
    stats, _ = guard.status(state)
    assert stats["last_5h"] == stats["selftask_5h"] == 1
    assert stats["aggregate_5h"] == 2


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_killed_wrapper_keeps_live_child_reserved_then_charges_once(state, commands, tmp_path, monkeypatch, cmd):
    limits(monkeypatch)
    hold = tmp_path / "hold"
    hold.touch()
    proc = start(cmd, commands)
    path = state / "inflight.json"
    try:
        wait_until((tmp_path / "starts").exists)
        wait_for_running(state)
        (token, info), = json.loads(path.read_bytes()).items()
        child = info["child_pid"]
        assert child != info["pid"] == proc.pid
        assert info["child_starttime"] == guard._proc_starttime(child)
        if sys.platform.startswith("linux"):
            assert info["child_starttime"] > 0
        proc.kill()
        proc.wait(timeout=5)
        os.kill(child, 0)
        assert guard.status(state)[0]["inflight_by_lane"]["batch"] == 1
        with admission(state) as denied:
            assert denied.status == "rate_limited"
        assert token in json.loads(path.read_bytes())
    finally:
        hold.unlink(missing_ok=True)
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)
    wait_until(lambda: guard.status(state)[0]["inflight_by_lane"]["batch"] == 0)
    assert guard.status(state)[0]["aggregate_5h"] == 1
    assert [r["admission_id"] for r in usage(state)] == [token]
    assert usage(state)[0]["status"] == "interrupted"


def test_child_identity_rejects_reused_pid(state, monkeypatch):
    now = time.time()
    info = {"ts": now, "pid": 1, "starttime": 10, "child_pid": 2, "child_starttime": 20}
    monkeypatch.setattr(guard, "_proc_starttime", lambda pid: 11 if pid == 1 else 20)
    assert guard._alive(info, now)
    assert not guard._alive({**info, "child_starttime": 21}, now)


@pytest.mark.parametrize("cmd", [AGY, CTL])
def test_config_sync_failure_blocks_both_launchers(state, commands, tmp_path, cmd):
    guard.tunables.update_config("agy-task", {"max_5h": 1})
    lock = guard.tunables.config_path("agy-task").parent / ".tunables.lock"
    lock.chmod(0o664)
    result = subprocess.run(cmd, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert result.returncode != 0 and "Traceback" not in result.stderr
    assert not (tmp_path / "starts").exists() and not usage(state)


@pytest.mark.parametrize("lock", [".batch-launch.lock", ".admit.lock", ".tunables.lock", "quota.json.lock"])
def test_deadline_bounds_guard_lock_waits(state, commands, tmp_path, lock):
    if lock == "quota.json.lock":
        commands["env"].pop("AGY_QUOTA_GUARD_DISABLE")
    if lock == ".tunables.lock":
        guard.tunables.update_config("agy-task", {"max_5h": 4})
    with guard.tunables.file_lock(state / lock):
        result = subprocess.run([*AGY, "--timeout", "1"], **commands, input="offline",
                                capture_output=True, timeout=4, check=False)
    assert result.returncode != 0 and json.loads(result.stdout)["status"] == "timeout"
    assert not (tmp_path / "starts").exists()
    assert usage(state) == []


@pytest.mark.parametrize("queue", ["pacing", "execution", "running"])
def test_agentctl_batch_deadline_covers_queue_and_child(state, commands, tmp_path, queue):
    commands["env"].update(AGY_EXEC_TIMEOUT="2" if queue == "running" else "1", AGY_TOOL_STALL_SEC="0")
    if queue == "pacing":
        guard.tunables.atomic_json(state / ".last-batch-ts", time.time())
        commands["env"]["AGY_BATCH_PACING_SEC"] = "12"
    if queue == "execution":
        commands["env"]["AGY_LOCK_ENABLED"] = "1"
    (tmp_path / "hold").touch()
    with guard.tunables.file_lock(state / ".lock"):
        result = subprocess.run(CTL, **commands, input="offline", capture_output=True, timeout=8, check=False)
    assert result.returncode == 124, result.stderr
    assert "总时限" in result.stderr
    assert (tmp_path / "starts").exists() is (queue == "running")
    assert [r["status"] for r in usage(state)] == (["timeout"] if queue == "running" else [])
    assert guard.status(state)[0]["inflight_by_lane"]["batch"] == 0


@pytest.mark.parametrize("quota", ["weekly", "lane"])
def test_unsafe_ledger_also_prevents_opencode_fallback(state, commands, tmp_path, quota):
    commands["env"]["OPENCODE_DISABLE"] = "0"
    if quota == "weekly":
        commands["env"].pop("AGY_QUOTA_GUARD_DISABLE")
        commands["env"]["FAKE_WEEKLY"] = "0.005"
    else:
        commands["env"]["AGY_TASK_MAX_5H"] = "1"
        guard.append_usage(state / "usage.jsonl", {"ts": time.time(), "status": "ok"})
    fallback = tmp_path / "opt/bin/opencode"
    fallback.write_text(
        "#!/usr/bin/env python3\nfrom pathlib import Path\n"
        "(Path.home() / 'fallback').touch()\n"
        "print('{\"type\":\"text\",\"part\":{\"text\":\"ok\"}}')\n"
    )
    fallback.chmod(0o755)
    lock = state / "usage.jsonl.lock"
    lock.touch()
    lock.chmod(0o664)
    result = subprocess.run(AGY, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert result.returncode != 0 and "ConfigError" in result.stderr
    assert not (tmp_path / "fallback").exists() and not (tmp_path / "starts").exists()
    lock.chmod(0o600)
    retry = subprocess.run(AGY, **commands, input="offline", capture_output=True, timeout=5, check=False)
    assert retry.returncode == 0 and (tmp_path / "fallback").exists(), retry.stderr
    assert json.loads(retry.stdout)["engine"] == "opencode"


def test_pending_replay_keeps_concurrent_live_reservations(state, monkeypatch):
    with admission(state, "interactive") as other:
        with monkeypatch.context() as m:
            def no_space(*_, **kwargs):
                raise OSError("disk full")

            m.setattr(guard, "append_usage", no_space)
            with pytest.raises(OSError), admission(state) as ticket:
                ticket.record["status"] = "ok"
            stats, _ = guard.status(state)
            assert stats["inflight_by_lane"]["interactive"] == 1
            assert stats["pending_usage_count"] == stats["aggregate_5h"] == 1
        with admission(state, "selftask") as recovered:
            assert recovered.token
            recovered.record["status"] = "ok"
        other.record["status"] = "ok"
    stats, _ = guard.status(state)
    assert stats["aggregate_5h"] == 3 and stats["pending_usage_count"] == 0
    assert {r["admission_id"] for r in usage(state)} == {ticket.token, recovered.token, other.token}
    assert json.loads((state / "inflight.json").read_bytes()) == {}


@pytest.mark.parametrize("status_reads", [0, 1, 3])
def test_old_success_replay_cannot_clear_three_newer_failures(state, status_reads):
    now = time.time()
    path = state / "usage.jsonl"
    for age in (30, 20, 10):
        guard.append_usage(path, {"ts": now - age, "status": "error"})
    old = {"ts": now - 60, "status": "ok", "lane": "batch", "admission_id": "late"}
    guard.tunables.atomic_json(state / "inflight.json", {"late": {"pending": old}})
    for _ in range(status_reads):
        assert guard.status(state)[0]["aggregate_5h"] == 4
    for _ in range(2):
        with admission(state) as ticket:
            assert ticket.status == "cooldown" and not ticket.token
        assert guard.status(state)[0]["pending_usage_count"] == 0
        # Force a fresh decision from the ledger, not the previous cooldown.
        (state / "cooldown.json").unlink()
    assert usage(state)[-1] == old and len(usage(state)) == 4
    assert guard.recent_batch_errors(usage(state), now - 25) == 2


def test_failure_order_breaks_timestamp_ties_by_ledger_position():
    ok = {"ts": 90, "status": "ok"}
    failed = {"ts": 90, "status": "error"}
    assert guard.recent_batch_errors([ok, failed, failed, failed], 0) == 3
    assert guard.recent_batch_errors([failed, failed, failed, ok], 0) == 0


@pytest.mark.parametrize("lock", ["usage.jsonl.lock", "cooldown.json.lock"])
def test_nested_admission_lock_uses_total_deadline(state, commands, tmp_path, lock):
    if lock == "usage.jsonl.lock":
        pending = {"ts": time.time(), "status": "ok", "admission_id": "retry"}
        guard.tunables.atomic_json(state / "inflight.json", {"retry": {"pending": pending}})
    else:
        for _ in range(3):
            guard.append_usage(state / "usage.jsonl", {"ts": time.time(), "status": "error"})
    with guard.tunables.file_lock(state / lock):
        result = subprocess.run([*AGY, "--timeout", "1"], **commands, input="offline",
                                capture_output=True, timeout=4, check=False)
        assert result.returncode != 0 and json.loads(result.stdout)["status"] == "timeout", result.stderr
        assert not (tmp_path / "starts").exists()
        assert not (state / "cooldown.json").exists()
    if lock == "usage.jsonl.lock":
        assert not usage(state)
        assert guard.status(state)[0]["aggregate_5h"] == 1
        assert guard.status(state)[0]["pending_usage_count"] == 0
        assert usage(state) == [pending]
    else:
        with admission(state) as ticket:
            assert ticket.status == "cooldown"


@pytest.mark.parametrize(("lock", "outcome"), [
    ("usage.jsonl.lock", "ok"), (".admit.lock", "ok"), (".admit.lock", "error"),
])
def test_finish_lock_timeout_preserves_result_and_one_charge(state, commands, tmp_path, lock, outcome):
    if outcome == "error":
        commands["env"]["FAKE_AGY_ERROR"] = "1"
    hold = tmp_path / "hold"
    hold.touch()
    ledger = state / "inflight.json"
    proc = start([*AGY, "--timeout", "2"], commands)
    try:
        wait_until((tmp_path / "starts").exists)
        wait_for_running(state)
        token, = json.loads(ledger.read_bytes())
        # An error must complete the chain. A success must break it even if
        # three failures were recorded by other tasks while this one ran.
        failures = 2 if outcome == "error" else 3
        for _ in range(failures):
            guard.append_usage(state / "usage.jsonl", {"ts": time.time() - 1, "status": "error"})
        receipt = state / f".pending-usage-{token}.json"
        with guard.tunables.file_lock(state / lock):
            before = time.time()
            hold.unlink()
            out, err = proc.communicate(timeout=4)
            assert proc.returncode == int(outcome == "error") and json.loads(out)["status"] == outcome, err
            assert "收尾锁超时" in err
            info = json.loads(ledger.read_bytes())[token]
            assert len(usage(state)) == failures
            if lock == ".admit.lock":
                assert info["phase"] == "running" and receipt.stat().st_mode & 0o777 == 0o600
                record = json.loads(receipt.read_bytes())
            else:
                record = info["pending"]
            assert record["ts"] >= before and record["admission_id"] == token
            assert record["status"] == outcome
            if outcome == "ok":
                assert record["usage"] == {"total_tokens": 123}
            else:
                assert record["error"] == "offline failure"
        for _ in range(2):
            stats, _ = guard.status(state)
            assert stats["aggregate_5h"] == stats["last_24h"] == failures + 1
            assert stats["pending_usage_count"] == stats["inflight_by_lane"]["batch"] == 0
            assert usage(state)[failures:] == [record] and not receipt.exists()
        with admission(state) as ticket:
            assert ticket.status == ("cooldown" if outcome == "error" else "")
    finally:
        hold.unlink(missing_ok=True)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_receipt_published_during_liveness_check_wins_over_interruption(state, monkeypatch):
    token = "a" * 32
    guard.tunables.atomic_json(state / "inflight.json", {token: {"phase": "running", "child_pid": 123}})
    record = {"admission_id": token, "ts": time.time(), "status": "error"}

    def exit_during_probe(info, now):
        guard.tunables.atomic_json(state / f".pending-usage-{token}.json", record)
        return False

    monkeypatch.setattr(guard, "_alive", exit_during_probe)
    for _ in range(2):
        assert guard.status(state)[0]["aggregate_5h"] == 1
        assert usage(state) == [record]


def test_opencode_usage_timeout_replays_once_without_charging_agy(state, commands, tmp_path):
    commands["env"]["OPENCODE_DISABLE"] = "0"
    guard.set_cooldown(state / "cooldown.json", "gemini-test", "offline")
    fallback = tmp_path / "opt/bin/opencode"
    fallback.write_text("""#!/usr/bin/env python3
import time
from pathlib import Path
(Path.home() / 'ready').touch()
while not (Path.home() / 'release').exists():
    time.sleep(.01)
print('{"type":"text","part":{"text":"ok"}}')
""")
    fallback.chmod(0o755)
    proc = start([*AGY, "--timeout", "2"], commands)
    try:
        wait_until((tmp_path / "ready").exists)
        with guard.tunables.file_lock(state / "usage.jsonl.lock"):
            with guard.tunables.file_lock(state / ".admit.lock"):
                (tmp_path / "release").touch()
                out, err = proc.communicate(timeout=4)
                assert proc.returncode == 0 and json.loads(out)["text"] == "ok", err
                assert "记账锁超时" in err and not usage(state)
            receipt, = state.glob(".pending-usage-*.json")
            rec = json.loads(receipt.read_text())
            assert rec["engine"] == "opencode" and rec["status"] == "ok"
            with guard.tunables.file_lock(state / ".admit.lock"):
                _, _, pending = guard._reconcile(state, time.time(), deadline=time.monotonic() + .05)
            assert pending == 1 and not receipt.exists()
        for _ in range(2):
            stats, _ = guard.status(state)
            assert stats["aggregate_5h"] == stats["pending_usage_count"] == 0
            assert usage(state) == [rec]
    finally:
        (tmp_path / "release").touch()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize(("cmd", "fault"), [
    (AGY, "kill"), (CTL, "kill"), (AGY, "term"), (CTL, "term"), (AGY, "lock_timeout"),
    (AGY, "exec_lock_timeout"),
])
def test_guard_recovers_between_popen_and_child_registration(state, commands, tmp_path, monkeypatch, cmd, fault):
    wrapper = """
import os, runpy, signal, subprocess, sys, time
from pathlib import Path
original = subprocess.Popen
def pause_after_spawn(*args, **kwargs):
    child = original(*args, **kwargs)
    Path("spawned").write_text(str(child.pid))
    end = time.monotonic() + 8
    while not Path("release").exists() and time.monotonic() < end:
        time.sleep(.01)
    if Path("terminate").exists():
        # Deliver SIGTERM while launch still owns the only reference to the child.
        os.kill(os.getpid(), signal.SIGTERM)
    return child
subprocess.Popen = pause_after_spawn
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    hold = tmp_path / "hold"
    hold.touch()
    ledger = state / "inflight.json"
    stamp = state / ".last-batch-ts"
    monkeypatch.setenv("AGY_BATCH_PACING_SEC", "15")
    commands["env"]["AGY_BATCH_PACING_SEC"] = "15"
    argv = [sys.executable, "-c", wrapper, *cmd[1:]]
    if fault.endswith("lock_timeout"):
        argv.extend(["--timeout", "2"])
    if fault == "exec_lock_timeout":
        argv.extend(["--exec-settings", "offline.json"])
    proc = start(argv, commands)
    try:
        wait_until((tmp_path / "starts").exists)
        # This fault targets launching, before the parent registers the child.
        spawned = tmp_path / "spawned"
        wait_until(lambda: spawned.exists() and spawned.read_text().isdigit())
        child = int(spawned.read_text())
        (token, info), = json.loads(ledger.read_bytes()).items()
        assert info["phase"] == "launching" and info["launch_started_at"] <= time.time()
        assert "child_pid" not in info and not stamp.exists()
        assert guard.status(state)[0]["inflight_by_lane"]["batch"] == 1
        before_fault = time.time()
        if fault == "kill":
            proc.kill()
            proc.wait(timeout=3)
            os.kill(child, 0)  # real child started, wrapper died before recording it
        else:
            with guard.tunables.file_lock(state / ".admit.lock"):
                if fault == "term":
                    (tmp_path / "terminate").touch()
                (tmp_path / "release").touch()
                # The next batch can take the launch lock before cleanup or
                # recovery can take the admission lock. Pacing must be durable.
                with guard.tunables.file_lock(state / ".batch-launch.lock", deadline=time.monotonic() + 4):
                    assert float(stamp.read_text()) >= before_fault
            if fault == "term":
                assert proc.wait(timeout=3) == 143
            else:
                out, err = proc.communicate(timeout=4)
                result = json.loads(out)
                assert result["status"] == "timeout" and "收尾锁超时" in err
                assert result["preflight"] is False
                assert result["had_side_effect_tool"] is (fault == "exec_lock_timeout")
            with pytest.raises(ProcessLookupError):
                os.kill(child, 0)
        # Attempt a second batch before status can repair the launcher's state.
        with guard.admit(state, "batch", "gemini-test", "offline", "fast", "/unused",
                         deadline=time.monotonic() + 1) as denied:
            assert denied.status == "timeout" and not denied.token
        for _ in range(2):
            stats, _ = guard.status(state)
            assert stats["aggregate_5h"] == stats["last_24h"] == 1
            assert stats["batch_pacing_remaining_sec"] > 0
            assert stats["inflight_by_lane"]["batch"] == 0
            assert float(stamp.read_text()) >= info["launch_started_at"]
            record, = usage(state)
            assert record["admission_id"] == token
            assert record["status"] == ("timeout" if fault.endswith("lock_timeout") else "interrupted")
            if fault == "kill":
                assert record["launch_unconfirmed"] is True
        assert len(usage(state)) == 1 and json.loads(ledger.read_bytes()) == {}
    finally:
        hold.unlink(missing_ok=True)
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)


@pytest.mark.parametrize(("existing", "started"), [(110, 99), (90, 105), (98, 99)])
def test_launching_recovery_never_moves_batch_clock_backwards(state, monkeypatch, existing, started):
    now = 100
    monkeypatch.setattr(guard.time, "time", lambda: now)
    monkeypatch.setenv("AGY_BATCH_PACING_SEC", "15")
    stamp = state / ".last-batch-ts"
    guard.tunables.atomic_json(stamp, existing)
    entry = {"pid": 0, "phase": "launching", "lane": "batch", "launch_started_at": started}
    guard.tunables.atomic_json(state / "inflight.json", {"dead": entry})
    with guard.admit(state, "batch", "gemini-test", "offline", "fast", "/unused",
                     deadline=time.monotonic() + 1) as denied:
        assert denied.status == "timeout" and not denied.token
    expected = max(existing, started, now)
    assert json.loads(stamp.read_text()) == expected
    assert guard.status(state)[0]["batch_pacing_remaining_sec"] == expected + 15 - now
