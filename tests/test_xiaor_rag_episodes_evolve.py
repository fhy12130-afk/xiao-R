"""Offline end-to-end examples for the WeChat context, retrieval and nightly review."""
import datetime as dt
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

CLUSTER = Path(__file__).resolve().parents[1] / "xiaor-cluster"
CORE = CLUSTER / "router-core"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(CORE))
    for key in ("HOME", "AGENTS", "XIAOR_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XIAOR_CONFIG", str(tmp_path / "xiaor.yaml"))
    monkeypatch.setenv("XIAOR_STATE_DIR", str(tmp_path / "router/state"))
    monkeypatch.setenv("ROUTER_BACKEND", "gemini")
    import alwayson
    import memory_index
    import router_core

    monkeypatch.setattr(router_core, "STATE", tmp_path / "router/state")
    monkeypatch.setattr(router_core, "SESSION_DIR", tmp_path / "router/sessions")
    monkeypatch.setattr(router_core, "ROOT", tmp_path)
    monkeypatch.setattr(alwayson, "ROOT", tmp_path)
    monkeypatch.delenv("XIAOR_MEMVEC_DISABLE", raising=False)
    monkeypatch.setattr(memory_index, "_memvec", Mock(return_value={"ok": True, "hits": []}))
    assert not (CORE / "state").exists()
    yield
    assert not (CORE / "state").exists()


@pytest.fixture
def db():
    import router_core
    with closing(router_core.db()) as conn:
        yield conn


def msg(role, text, stamp):
    return {"role": role, "content": text, "_ts": stamp}


def test_reply_silence_long_tasks_and_orphans():
    import wechat_episodes as ep

    start = 1_800_000_000
    rows = [msg("user", "跑一下盲测", start),
            dict(msg("assistant", "跑完了", start + 1800), _proactive=True),
            msg("user", "另一个问题", start + 3300)]
    first, second = ep.segment_wechat_episodes(rows)
    assert first["messages"] == rows[:2] and first["has_user_turn"]
    assert ep.is_episode_sealed(first, start + 3000)
    assert not ep.is_episode_sealed(first, start + 2999)
    assert not ep.is_episode_sealed(second, start + 90000)
    assert first["episode_id"] == ep.segment_wechat_episodes(rows[:2])[0]["episode_id"]
    assert len(ep.segment_wechat_episodes([rows[0], msg("user", "重发", start + 7200)])) == 2
    assert len(ep.segment_wechat_episodes([rows[0], msg("assistant", "迟到", start + 9000)])) == 1
    for gap in (1199, 1200):
        split = ep.segment_wechat_episodes([rows[1], msg("user", "收到", start + 1800 + gap)])
        assert len(split) == (1 if gap < 1200 else 2)
    unknown = ep.segment_wechat_episodes([rows[0], msg("assistant", "完成", "无时间")])[0]
    assert unknown["end_ts"] is None and not ep.is_episode_sealed(unknown, start + 90000)


def test_recent_wechat_can_extend_window_without_changing_default(tmp_path):
    import session_history as sh

    directory = tmp_path / ".weclaw"
    (directory / "logs").mkdir(parents=True)
    (directory / "router-owner.json").write_text(json.dumps({"User": "a", "Account": "b"}))
    rows = [{"wechat_user": "a", "account_id": "b", "ts": "2026-12-24T12:00:00+08:00",
             "direction": "inbound", "message": f"原话{i:02}"} for i in range(40)]
    rows.append(dict(rows[-1], wechat_user="other", message="不能读"))
    (directory / "logs/2026-12-24.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    recent = sh.recent_wechat()
    assert len(recent) == 32 and recent[0]["content"] == "原话08"
    extended = sh.recent_wechat(max_items=120, max_chars=120000)
    assert len(extended) == 40 and extended[-32:] == recent
    assert sh.recent_wechat(max_items=40, max_chars=4) == recent[-1:]


def test_offline_episode_markdown_cards_and_real_rag(tmp_path, monkeypatch):
    import alwayson
    import memory_daily as md
    import memory_index as mi
    import router_core
    import wechat_episodes as ep

    monkeypatch.setattr(md, "agy_json", Mock(side_effect=AssertionError("offline")))
    now = int(time.time())
    rows = [msg("user", "桥墩爆炸GNN论文5", now-6000), msg("assistant", "盲测组留出北区。另有细节。", now-5900),
            msg("assistant", "未互动警报\n冗余", now-4500),
            msg("user", "另一个工程", now-3000), msg("assistant", "停用分组", now-2900)]
    state = tmp_path / "router/state"
    args = {"home": tmp_path, "state": state, "now_ts": now, "use_llm": False, "messages": rows}
    assert ep.flush_sealed_episodes(**args)["written"] == 3
    assert ep.flush_sealed_episodes(**args)["written"] == 0
    with closing(sqlite3.connect(mi.index_path(state))) as c:
        assert c.execute("select count(*) from episodes").fetchone()[0] == 3
        assert c.execute("select topic,summary from episodes where not has_user_turn").fetchone() == (
            "后台通知（未互动）", "未互动警报")
    directory = tmp_path / "router/longterm/episodes"
    files = list(directory.glob("????-??.md"))
    assert files and directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in files)
    text = "".join(p.read_text() for p in files)
    assert text.count("## ") == 2 and "未互动警报" not in text
    assert "- 结论摘要：盲测组留出北区。" in text and "关键对话摘录" in text
    mi.refresh(home=tmp_path, state=state, force=True)
    hits = mi.search("桥墩爆炸GNN", state=state, scope="episode", use_vectors=False)
    assert hits[0]["source"] == "episode" and "北区" in hits[0]["text"]
    assert mi.SOURCE_WEIGHT["episode"] > mi.SOURCE_WEIGHT["chat"]
    assert not mi.search("未互动警报", state=state, scope="episode")
    start, end = map(int, hits[0]["lines"].split("-"))
    original = router_core.tool(None, "memory_get", {"path": hits[0]["path"], "from_line": start,
                                                       "to_line": end}, "wechat")
    assert "北区" in original["text"] and "停用分组" not in original["text"]
    assert "盲测组留出北区" in mi.auto_recall("那它的盲测组呢", context_hint="桥墩爆炸GNN论文5")
    history, hint = alwayson._format_episode_history(rows, now_ts=now, state=state, tool_ctx_text="旧回执")
    assert history.count("往期交互块") == 3 and "后台通知（未互动）" in history
    assert "当前进行" not in history and "旧回执" not in history and not hint
    md.agy_json.assert_not_called()


def test_timer_retry_summary_and_hot_path_without_model(tmp_path, monkeypatch):
    import alwayson
    import memory_daily as md
    import session_history
    import wechat_episodes as ep

    now = time.time()
    rows = [msg("user", "核对论文 --password private-fixture", now-3700),
            msg("assistant", "盲测完成", now-3600), msg("assistant", "状态通知", now-2000)]
    recent = Mock(return_value=rows)
    monkeypatch.setattr(session_history, "recent_wechat", recent)
    llm = Mock(side_effect=[{"deferred": True}, {"topic": "论文盲测", "summary": "核对完成并保留对照。"}])
    monkeypatch.setattr(md, "agy_json", llm)
    kwargs = {"home": tmp_path, "state": tmp_path / "router/state"}
    assert md.tick(**kwargs)["flush"] == {"ok": True, "new": 0, "written": 0}
    recent.assert_called_once_with(max_items=120, max_chars=120000)
    assert llm.call_count == 1 and "private-fixture" not in llm.call_args.args[1]
    assert llm.call_args.args[0] == "episode-summary"
    assert llm.call_args.kwargs == {"model": md.FLUSH_MODEL, "timeout": 120}
    pending, _ = alwayson._format_episode_history(rows, now_ts=now)
    assert "盲测完成" in pending and "private-fixture" not in pending and llm.call_count == 1
    md.flush(**kwargs)
    md.flush(**kwargs)
    history, hint = alwayson._format_episode_history(rows, now_ts=now, query_text="刚才那个呢")
    assert "主题：论文盲测" in history and "核对完成并保留对照" in history and hint == "论文盲测"
    assert llm.call_count == 2
    assert "private-fixture" not in next((tmp_path / "router/longterm/episodes").glob("*.md")).read_text()
    monkeypatch.setattr(ep, "flush_sealed_episodes", Mock(side_effect=OSError("unavailable")))
    assert md.flush(**kwargs) == {"ok": True, "new": 0, "written": 0}


def test_episode_vector_sync_and_sliding_window_are_idempotent(tmp_path):
    import memory_index as mi
    import wechat_episodes as ep

    now = time.time()
    rows = [msg("user", "论文盲测", now-4500), msg("assistant", "需要分组", now-4490),
            msg("user", "确认按区域", now-4400), msg("assistant", "北区留出", now-4390)]
    assert ep.flush_sealed_episodes(home=tmp_path, messages=rows, use_llm=False)["written"] == 1
    assert mi._memvec.call_args.args[0] == "/sync"
    assert ep.flush_sealed_episodes(home=tmp_path, messages=rows[2:], use_llm=False)["written"] == 0
    with closing(sqlite3.connect(mi.index_path())) as conn:
        (chunk_id, digest), = conn.execute("select id,hash from chunks where source='episode'").fetchall()
    # No lexical overlap. The vector service must point to a current chunk hash.
    mi._memvec.return_value = {"ok": True, "hits": [[chunk_id, 0.92, digest]]}
    hits = mi.search("holdout", scope="episode")
    assert len(hits) == 1 and hits[0]["vec"] == 0.92 and "北区" in hits[0]["text"]
    mi._memvec.return_value = {"ok": True, "hits": [[chunk_id, 0.92, "obsolete"]]}
    assert not mi.search("holdout", scope="episode")


def test_invalid_summary_retries_without_blocking_later_topics(tmp_path, monkeypatch):
    import memory_daily as md
    import wechat_episodes as ep

    now = time.time()
    rows = [msg("user", "第一个问题", now-4500), msg("assistant", "一", now-4490),
            msg("user", "另一个问题", now-2500), msg("assistant", "二", now-2490)]
    agy = Mock(side_effect=[{"topic": ""}, {"topic": "第二项", "summary": "已完成第二项"},
                            {"status": "cooldown"}, {"topic": "第一项", "summary": "已完成第一项"}])
    monkeypatch.setattr(md, "agy_json", agy)
    result = ep.flush_sealed_episodes(home=tmp_path, messages=rows)
    assert result["written"] == result["deferred"] == 1
    assert ep.flush_sealed_episodes(home=tmp_path, messages=rows)["deferred"] == 1
    assert ep.flush_sealed_episodes(home=tmp_path, messages=rows)["written"] == 1
    assert agy.call_count == 4


def test_card_selection_and_active_turn_budgets():
    import alwayson

    now = time.time()
    rows = []
    for i in range(5):
        stamp = now - (5 - i) * 4000
        rows.extend([msg("user", f"项目{i}", stamp), msg("assistant", "已核实", stamp+1),
                     msg("assistant", f"告警{i}", stamp+2000)])
    text, _ = alwayson._format_episode_history(rows, now_ts=now)
    assert text.count("往期交互块") == 4 and "项目0" not in text and "告警" not in text
    text, _ = alwayson._format_episode_history(rows[-6:], now_ts=now)
    assert text.count("往期交互块") == 3 and "告警4" in text and "告警3" not in text
    long = "长" * 1799 + "尾"
    active = [msg("user", "论文5" + "甲"*300, now-45), msg("assistant", long, now-30),
              msg("user", "盲测组怎么分", now-20), msg("assistant", "按区域", now-10)]
    text, hint = alwayson._format_episode_history(rows + active, now_ts=now)
    assert long in text and "论文5" in hint and "盲测组" in hint and len(hint) <= 160
    assert long in alwayson._format_history_messages(active)
    many = [msg("user", "甲"*3100, now-1)] * 12
    text, _ = alwayson._format_episode_history(many, now_ts=now)
    assert "甲"*2800 in text and "甲"*2801 not in text and len(text.split("\n", 1)[1]) <= 7500


def test_receipts_are_redacted_bounded_and_expire(db):
    import wechat_episodes as ep

    stamp = 1_800_000_000
    for i in range(3):
        steps = [{"tool": f"tool{j}", "ok": True, "result": {"password": "hidden-fixture", "body": "值"*700}}
                 for j in range(5)]
        ep.record_turn_tool_receipts(db, "wechat", "wechat", f"第{i}轮", steps, ts=stamp+i)
    ep.record_turn_tool_receipts(db, "wechat", "wechat", "没查工具", [], ts=stamp+4)
    raw = db.execute("select v from settings where k like 'recent_tool_ctx:%'").fetchone()[0]
    assert "hidden-fixture" not in raw and len(raw) <= 1800
    cached = ep.load_active_tool_receipts(db, "wechat", "wechat", now_ts=stamp+10)
    assert len(cached) <= 1800 and "第0轮" not in cached and "第1轮" in cached and "第2轮" in cached
    assert "tool0" not in cached and "tool4" in cached and "值"*451 not in cached
    assert not ep.load_active_tool_receipts(db, "terminal", "wechat", now_ts=stamp+10)
    assert "第2轮" in ep.load_active_tool_receipts(db, "wechat", "wechat", now_ts=stamp+1201)
    assert not ep.load_active_tool_receipts(db, "wechat", "wechat", now_ts=stamp+1202)


def test_chat_uses_receipts_and_context_only_inside_wechat_block(db, monkeypatch):
    import alwayson
    import memory_index
    import session_history

    prompts = []
    long_answer = "核实" * 899 + "结束"
    plans = iter([{"mode": "act", "reply": "", "need_followup": True,
                   "actions": [{"tool": "report", "args_json": "{}"}]},
                  *[{"mode": "reply", "reply": reply, "actions": [], "need_followup": False}
                    for reply in (long_answer, "按区域", "其他答复", "新话题")]])

    def backend(cmd, **kwargs):
        prompts.append(kwargs["input"])
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "data": next(plans)}), "")

    monkeypatch.setattr(alwayson.subprocess, "run", backend)
    monkeypatch.setattr(alwayson, "_workspace_auto_commit", lambda *a: None)
    monkeypatch.setattr(alwayson, "_compact_context_pack", lambda *a: "")
    monkeypatch.setattr(session_history, "append", lambda *a: None)
    monkeypatch.setattr(session_history, "label_auto", lambda *a: None)
    recall = Mock(return_value="")
    monkeypatch.setattr(memory_index, "auto_recall", recall)
    tool = Mock(return_value="分组回执北区")
    stamp = int(time.time())

    def chat(query, history, ts, origin="wechat"):
        return alwayson.chat_with_gemini(
            db, "owner", query, origin, sysmsg="测试", messages=history+[msg("user", query, ts)],
            available_tools=[{"name": "report"}], tool_fn=tool, workers_list=[], turn_state={"user_ts": ts})

    first = "桥墩爆炸GNN论文5"
    assert chat(first, [], stamp) == long_answer
    rows = [msg("user", first, stamp), msg("assistant", long_answer, stamp+1)]
    assert chat("那它的盲测组呢", rows, stamp+120) == "按区域"
    assert "分组回执北区" in prompts[-1] and long_answer in prompts[-1]
    assert recall.call_args.kwargs["context_hint"] == first and tool.call_count == 1
    chat("那它的盲测组呢", rows, stamp+120, "terminal")
    assert "分组回执北区" not in prompts[-1] and "当前进行中的对话" not in prompts[-1]
    chat("全新问题", rows, stamp+1500)
    assert "往期交互块" in prompts[-1] and "分组回执北区" not in prompts[-1]
    assert recall.call_args.kwargs["context_hint"] == ""


def test_recall_filters_acknowledgements_and_joins_only_followups(monkeypatch):
    import memory_index as mi

    search = Mock(return_value=[])
    monkeypatch.setattr(mi, "search", search)
    for text in ("好", "好的", "收到！", "行", "嗯", "谢谢。", "/记忆 配置路径", "【定时】每日报告"):
        assert mi.auto_recall(text, context_hint="论文5") == ""
    assert mi.auto_recall("短问题") == ""
    search.assert_not_called()
    mi.auto_recall("那论文5呢", context_hint="桥墩爆炸GNN")
    assert search.call_args.args[0] == "桥墩爆炸GNN 那论文5呢" and search.call_args.kwargs["k"] == 4
    mi.auto_recall("上次" + "方案"*20, context_hint="甲"*200)
    assert search.call_args.args[0].startswith("甲"*160 + " 上次")
    mi.auto_recall("独立查询"*100, context_hint="不应拼接")
    assert search.call_args.args[0] == "独立查询"*75


def test_owner_notes_survive_worker_flood(tmp_path):
    import memory_daily as md

    md.append(["论文5盲测按桥墩分组"], home=tmp_path, tag="长期", stamp=False)
    md.append(["上午拍板不用旧模板"], home=tmp_path, tag="对话", refs=["chat#L1-2"])
    md.append(["复核完再归档"], home=tmp_path, tag="小r记")
    md.append([f"通知{i:02} " + "流水线告警"*12 for i in range(30)], tag="worker", home=tmp_path)
    md.append(["发布完成"], tag="发版", home=tmp_path)
    short = md.read_recent(1200, home=tmp_path)
    assert "上午拍板不用旧模板" in short
    assert sum(len(s) for s in short.splitlines() if "〔worker〕" in s or "〔发版〕" in s) <= len(short) / 5
    md.append(["已确认的参数" * 60], home=tmp_path, tag="对话")
    out = md.read_recent(1200, home=tmp_path)
    assert all(t in out for t in ("论文5盲测按桥墩分组", "上午拍板不用旧模板", "复核完再归档"))
    assert "出处" not in out and len(out) <= 1200
    machine = [s for s in out.splitlines() if "〔worker〕" in s or "〔发版〕" in s]
    assert len(machine) == 2 and len("\n".join(machine)) <= 240
    assert "通知29" in machine[0] and "发布完成" in machine[-1]
    assert "上午拍板不用旧模板" in md.read_recent(150, home=tmp_path)


def test_ask_uses_retrievable_rules_and_omits_directory(tmp_path, db, monkeypatch):
    import alwayson
    import memory_index as mi
    import router_core as rc
    import session_history

    directory = tmp_path / "router/memory"
    directory.mkdir(exist_ok=True)
    (directory / "MEMORY.md").write_text("".join(f"- [项目](共享文件{i}.md) 细节\n" for i in range(89)))
    (directory / "共享文件1.md").write_text("# 论文配置\n桥墩数据按地区归组\n")
    for i in range(8):
        rc.memory.command(db, "/remember", f"保留配色方案{i}" + "细节"*70, "wechat", "owner")
    for i in range(4):
        rc.memory.command(db, "/remember", f"禁止操作样本{i}", "wechat", "owner")
    monkeypatch.setattr(rc, "PERSONA", CORE / "persona.md")
    monkeypatch.setattr(rc, "INSTRUCTIONS", CORE / "instructions.md")
    monkeypatch.setattr(rc, "workers", list)
    monkeypatch.setattr(session_history, "recent_wechat", lambda: [msg("assistant", "未互动", time.time()-1400)])
    chat = Mock(return_value="完成")
    monkeypatch.setattr(alwayson, "chat_with_gemini", chat)
    assert rc.ask(db, "owner", "查一下论文配置", "wechat") == "完成"
    prompt = chat.call_args.kwargs["sysmsg"]
    assert "共享记忆目录" not in prompt and "共享文件" not in prompt and "保留配色" not in prompt
    assert "RAG 优先" in prompt and "memory_search" in prompt and "memory_get" in prompt
    assert prompt.count("禁止操作样本") == 3
    assert chat.call_args.kwargs["messages"][0]["role"] == "assistant"
    mi.refresh()
    assert mi.search("保留配色方案", scope="rules")[0]["path"] == "db:memory_notes"
    assert mi.search("桥墩数据", scope="shared")[0]["path"].endswith("共享文件1.md")


def test_compact_prompt_includes_recent_facts_and_limits_static_context(tmp_path, db, monkeypatch):
    import alwayson
    import casebook
    import memory_daily
    import router_memory

    monkeypatch.setattr(alwayson, "list_pending_reviews", list)
    monkeypatch.setattr(alwayson, "live_state", lambda *a, **kw: "实"*1600)
    monkeypatch.setattr(casebook, "choices", lambda c: [])
    longterm = tmp_path / "router/longterm"
    longterm.mkdir()
    (longterm / "MEMORY.md").write_text("- " + "常"*1600)
    profile = tmp_path / "router/person/profile.md"
    profile.parent.mkdir(exist_ok=True)
    profile.write_text("- " + "像"*1500)
    daily = Mock(return_value="短记")
    monkeypatch.setattr(memory_daily, "read_recent", daily)
    empty = alwayson._compact_context_pack(db, [])
    assert "phone_choices" not in empty and "confirmed_facts" not in empty
    assert "待拍板复核：无；待触发定时器：无" in empty
    assert "实"*1500 in empty and "实"*1501 not in empty and "live_state(scope, fresh=True)" in empty
    assert "常"*1398 in empty and "常"*1400 not in empty and "像"*1198 in empty and "像"*1200 not in empty
    daily.assert_called_once_with(1200)
    now = dt.datetime.now(dt.timezone.utc)
    for i, hours in enumerate([90, 47, 40, 3, 1, 60]):
        router_memory.record_fact(db, f"事实{i}", "核实", "wechat", (now-dt.timedelta(hours=hours)).isoformat())
    monkeypatch.setattr(casebook, "choices", lambda c: [{"title": "待办甲"}])
    full = alwayson._compact_context_pack(db, [])
    assert "phone_choices" in full and "待办甲" in full
    assert all(f"事实{i}" in full for i in (2, 3, 4))
    assert all(f"事实{i}" not in full for i in (0, 1, 5))


def test_rem_deep_and_subject_merge_use_deep_tier(tmp_path, monkeypatch):
    import memory_daily as md
    import memory_dream as dream

    paths = dream.ensure_layout(tmp_path)
    assert (paths["base"] / "episodes").stat().st_mode & 0o777 == 0o700
    md.append(["论文5已确定盲测分组方案"], tag="长期", home=tmp_path)
    assert dream.light(home=tmp_path)["new"] == 1
    agy = Mock(side_effect=[{"themes": ["论文5"]}, {"ops": []}])
    monkeypatch.setattr(md, "agy_json", agy)
    rem = dream.rem(home=tmp_path)
    assert rem["themes"] == ["论文5"]
    assert dream.deep(home=tmp_path, rem_out=rem)["passed"] == 1
    assert [c.args[0] for c in agy.call_args_list] == ["memory-dream-rem", "memory-dream-deep"]
    assert all(c.kwargs["tier"] == "deep" and c.kwargs["timeout"] == 420 for c in agy.call_args_list)
    assert all(s in agy.call_args.args[1] for s in ("红线", "快照", "replace", "skip", "episodes/"))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    nightly = runpy.run_path(str(CLUSTER / "control-plane/dream-nightly"))
    call = Mock(return_value={"merges": []})
    monkeypatch.setitem(nightly["_llm_merge_subjects"].__globals__, "_call_agy_json", call)
    nightly["_llm_merge_subjects"]([])
    assert call.call_args.kwargs == {"tier": "deep", "timeout": 300}


def test_deep_replaces_project_snapshot_and_preserves_red_lines(tmp_path, monkeypatch):
    import memory_daily as md
    import memory_dream as dream

    paths = dream.ensure_layout(tmp_path)
    paths["config"].write_text(json.dumps({"shadow": False}))
    rules = [f"- 2026-10-01 禁止更改样本组{i}的原始数据" for i in range(7)]
    old = "- 2026-10-01 论文5等待选择盲测组"
    paths["memory"].write_text(dream._render({"长期约定与偏好": rules, "项目与配置": [old]}))
    new = "论文5已确定北区作为盲测组"
    md.append([new], tag="长期", home=tmp_path)
    dream.light(home=tmp_path)
    op = {"op": "replace", "section": "项目与配置", "text": new, "replaces": old, "candidate_ids": [1]}
    monkeypatch.setattr(md, "agy_json", Mock(return_value={"ops": [op]}))
    result = dream.deep(home=tmp_path)
    assert result["replaced"] == [old]
    text = paths["memory"].read_text()
    assert text.count("论文5") == 1 and new in text and old not in text
    assert all(rule in text for rule in rules)
    assert old in next(paths["archive"].glob("*.md")).read_text()


QUOTE = "我说过先查原文再决定"
DIGEST = "昨晚漏查了分组决定。下次先核对原文。"


def finding(code="missed_rag_search", **overrides):
    return {"code": code, "kind": "memory_miss", "severity": "high", "title": "补查分组决定",
            "evidence_quote": QUOTE, "diagnosis": "追问时没查历史决定",
            "expected_fix": "追问应关联当前论文主题检索", "acceptance": "离线追问命中分组决定",
            "modules": ["alwayson.py"], **overrides}


@pytest.fixture
def inspection(tmp_path, monkeypatch):
    import evolve_inspector
    import session_history

    core = tmp_path / "router/core"
    core.mkdir(parents=True)
    (core / "alwayson.py").write_text("# fixture\n")
    now = time.time()
    rows = [msg("user", QUOTE, now-90), msg("assistant", "我这就去查", now-80)]
    monkeypatch.setattr(session_history, "recent_wechat", Mock(return_value=rows))

    def run(*findings, **opts):
        data = {"morning_digest": DIGEST, "findings": list(findings)}
        return evolve_inspector.run_nightly_dialogue_inspection(
            tmp_path, now=opts.pop("now", now), llm_fn=lambda prompt, schema: data, **opts)

    return run


def test_inspection_grounding_dry_dedupe_failed_reopen_and_frozen(tmp_path, inspection, monkeypatch):
    import evolve_client
    import session_history

    evolve = tmp_path / "router/evolve"
    valid = finding(modules=["alwayson.py", "missing.py", "../protected/x.py"])
    invalid = [finding("invented", evidence_quote="完全没有说过这句话"), finding("tiny", evidence_quote="我说过"),
               finding("no_modules", modules=["missing.py"])]
    trial = inspection(valid, *invalid, dry=True)
    assert trial["rejected_ungrounded"] == 2 and trial["submitted"] == [] and not evolve.exists()
    report = inspection(valid, *invalid)
    assert report["reviewed_episodes"] == 1 and report["rejected_ungrounded"] == 2
    assert len(report["submitted"]) == 1 and report["submitted"][0]["ok"]
    ticket, = (evolve / "inbox").glob("*.md")
    body = ticket.read_text()
    assert "inspector_code: missed_rag_search" in body and "alwayson.py" in body and QUOTE in body
    assert "missing.py" not in body and "invented" not in body
    tomorrow = time.time() + 86400
    monkeypatch.setattr(evolve_client, "_now", lambda: dt.datetime.fromtimestamp(tomorrow).astimezone())
    session_history.recent_wechat.return_value = [msg("user", QUOTE, tomorrow-90)]
    assert inspection(valid, now=tomorrow)["submitted"][0]["existing"]
    plans = evolve / "plans"
    plans.mkdir(exist_ok=True)
    plan = plans / f"{ticket.stem}.json"
    record = {"id": ticket.stem, "status": "reviewing", "expected": "inspector_code: missed_rag_search"}
    plan.write_text(json.dumps(record))
    ticket.unlink()
    assert inspection(valid, now=tomorrow)["submitted"][0]["existing"]
    plan.write_text(json.dumps(dict(record, status="failed")))
    reopened = inspection(valid, now=tomorrow)["submitted"][0]
    assert reopened["ok"] and not reopened.get("existing") and reopened["id"] != ticket.stem
    evolve_client.update_flag(tmp_path, "frozen", True)
    blocked = inspection(finding("new_issue"), now=tomorrow)["submitted"][0]
    assert not blocked["ok"] and "frozen" in blocked["error"]
    assert len(list((evolve / "inbox").glob("*.md"))) == 1


def test_inspector_prioritizes_high_and_submits_all_grounded_findings(tmp_path, inspection):
    result = inspection(finding("last", severity="medium"), finding("first"), finding("second"),
                        finding("third"), finding("third"))
    assert [item["code"] for item in result["submitted"]] == ["first", "second", "third", "last"]
    assert all(item["ok"] for item in result["submitted"])
    retry = inspection(finding("second"), finding("another"))
    assert retry["submitted"][0]["existing"] and retry["submitted"][1]["ok"]
    assert len(list((tmp_path / "router/evolve/inbox").glob("*.md"))) == 5


def test_inspector_only_stops_for_freeze(inspection, monkeypatch):
    import evolve_client

    submit = Mock(side_effect=[{"ok": False, "error": "quota"}, {"ok": True, "id": "new"},
                               {"ok": False, "error": "frozen：进化已冻结"}])
    monkeypatch.setattr(evolve_client, "submit_proposal", submit)
    result = inspection(finding("first"), finding("second"), finding("third"), finding("fourth"))
    assert [item["code"] for item in result["submitted"]] == ["first", "second", "third"]


def test_inspector_filters_window_redacts_and_reads_real_hops(tmp_path, monkeypatch):
    import evolve_inspector as ei
    import memory_daily as md
    import session_history as sh

    now = time.time()
    rows = [msg("user", "前日的用户消息", now-90000), msg("assistant", "无回复通知", now-100),
            msg("user", "未来消息", now+60)]
    monkeypatch.setattr(sh, "recent_wechat", Mock(return_value=rows))
    agy = Mock(return_value={"morning_digest": DIGEST, "findings": [finding(evidence_quote="这次    重复派工了")]})
    monkeypatch.setattr(md, "agy_json", agy)
    assert ei.run_nightly_dialogue_inspection(tmp_path, now=now)["skipped"] == "no_conversations"
    agy.assert_not_called()
    sh.recent_wechat.assert_called_once_with(max_items=160, max_chars=120000)
    actions = [{"tool": "assign", "ok": False, "result": {"token": "hidden-fixture"}}]
    sh.append("trace", "Router AI", [
        sh.message("user", "这次 重复派工了 --password hidden-fixture", now-90, "1"),
        sh.message("assistant", "[hop1 actions] " + json.dumps(actions), now-80, "2"),
        sh.message("assistant", "[hop2 actions] 工具超时", now-75, "3"),
        sh.message("assistant", "无效时间", "broken", "4"),
    ])
    usage = tmp_path / "usage.jsonl"
    events = [{"name": "router-chat", "seconds": 46}, {"name": "slow_steps", "steps": 5},
              {"name": "many_tools", "tool_calls": 6}, {"name": "failed_step", "status": "timeout"},
              {"name": "fast_step", "steps": 4}, {"name": "old_step", "ts": now-90000, "steps": 9}]
    usage.write_text("".join(json.dumps({"ts": now-70, **e}) + "\n" for e in events))
    assert ei.run_nightly_dialogue_inspection(tmp_path, now=now, use_llm=False)["submitted"] == []
    agy.assert_not_called()
    report = ei.run_nightly_dialogue_inspection(tmp_path, now=now, dry=True, usage_path=usage)
    assert len(report["findings"]) == 1
    assert agy.call_args.args[0] == "evolve-dialogue-inspector"
    assert agy.call_args.kwargs == {"tier": "deep", "lane": "xiaor-bg", "timeout": 420}
    prompt = agy.call_args.args[1]
    for token in ("[hop1 actions]", "[hop2 actions]", "assign", "工具超时", "router-chat", "slow_steps",
                  "many_tools", "failed_step"):
        assert token in prompt
    for token in ("hidden-fixture", "前日的用户消息", "未来消息", "fast_step", "old_step", "无效时间"):
        assert token not in prompt
    assert not (tmp_path / "router/evolve").exists()


def test_review_report_reaches_morning_briefing_only(tmp_path, monkeypatch, inspection, capsys):
    import evolve_client
    import patrol

    report = inspection(finding())
    path = tmp_path / "router/evolve/reports" / f"nightly-review-{report['date']}.json"
    assert json.loads(path.read_text()) == report
    assert path.stat().st_mode & 0o777 == 0o600
    section = "自我复盘 " + DIGEST
    assert section in evolve_client.format_morning_diff(tmp_path)
    checks = {key: [] for key in ("high_issues", "decision_issues", "deadlocks", "stalled_oneshots",
                                 "stale_inbox", "service_alerts", "disk_alerts", "mem_sync", "wechat_fail")}
    snapshot = {"now_str": report["date"], "workers": [], "checks": checks, "pending_reviews": [], "timers": [],
                "live_md": "", "open_decisions": "", "recent_patrol": [],
                "usage_24h": {"claude_cost_usd": 0.0, "gemini_runs": 0, "markdown": ""}}
    monkeypatch.setattr(patrol, "_collect_briefing_snapshot", lambda cfg, slot: {**snapshot, "slot": slot})
    for slot in ("11:50", "23:00"):
        assert patrol.run_briefing({"patrol": {"enabled": True}}, dry=True, no_llm=True, slot=slot, as_json=True) == 0
        out = json.loads(capsys.readouterr().out)
        assert not out["wechat_sent"]
        for field in ("wechat_text", "summary_md_preview"):
            assert (section in out[field]) == (slot == "11:50")
    for stamp in (time.time()-86401, time.time()+60):
        os.utime(path, (stamp, stamp))
        assert "自我复盘" not in evolve_client.format_morning_diff(tmp_path)


def test_nightly_runs_inspection_before_perf(tmp_path, monkeypatch):
    import evolve_inspector
    import perf_audit

    monkeypatch.setattr(sys, "path", sys.path.copy())
    nightly = runpy.run_path(str(CLUSTER / "control-plane/dream-nightly"))
    calls = []
    monkeypatch.setattr(perf_audit, "run_nightly_perf_audit", lambda *a, **kw: calls.append("perf") or {})

    def inspector(home, *, dry, use_llm):
        assert home == tmp_path and dry and use_llm
        calls.append("inspect")
        return {"ok": True, "reviewed_episodes": 1, "findings": [], "submitted": [], "morning_digest": DIGEST}

    monkeypatch.setattr(evolve_inspector, "run_nightly_dialogue_inspection", inspector)
    ok, summary = nightly["run_person_distill_and_evolve"](dry=True)
    assert ok and calls == ["inspect", "perf"] and DIGEST in summary
    assert not (tmp_path / "router/evolve/reports").exists()
