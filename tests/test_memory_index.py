"""memory_index (M1): chunking, CJK bigram BM25 search, refresh, safety and get."""

import json
import os
from pathlib import Path
import sqlite3
import time

import pytest

ROUTER = Path(__file__).resolve().parents[1] / "xiaor-cluster" / "router-core"


@pytest.fixture
def mi(tmp_path, monkeypatch):
    for key in ("HOME", "AGENTS", "XIAOR_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XIAOR_CONFIG", str(tmp_path / "xiaor.yaml"))
    state = tmp_path / "router/state"
    state.mkdir(parents=True)
    monkeypatch.setenv("XIAOR_STATE_DIR", str(state))
    monkeypatch.setenv("XIAOR_MEMVEC_DISABLE", "1")
    monkeypatch.syspath_prepend(str(ROUTER))
    import memory_index

    return memory_index


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _session(path: Path, title: str, rows):
    lines = [json.dumps({"type": "router_title", "title": title}, ensure_ascii=False)]
    for role, text, stamp in rows:
        lines.append(json.dumps({"type": role, "timestamp": stamp,
                                 "message": {"role": role, "content": text}}, ensure_ascii=False))
    _write(path, "\n".join(lines) + "\n")


def test_segment_and_query_tokens(mi):
    assert mi.segment("称谓偏好 OpenCode v6") == "称谓 谓偏 偏好 opencode v6"
    toks = mi.query_tokens("之前称谓怎么定的？")
    assert "称谓" in toks and "怎么" not in toks and "之前" not in toks


def test_chunk_markdown_tracks_headings_lines_and_splits_long(mi):
    text = "---\nname: x\n---\n# 标题\n\n## 子节\n- 2026-11-24 第一条\n- 第二条\n\n" + "长" * 1500 + "。\n"
    chunks = mi.chunk_markdown(text, max_chars=600)
    assert chunks[0]["title"] == "标题 / 子节"
    assert chunks[0]["start"] == 7
    assert all(len(c["text"]) <= 620 for c in chunks)
    assert len(chunks) >= 3


def test_refresh_search_get_and_incremental(mi, tmp_path):
    home = tmp_path
    _write(home / "router/ctx/claude/projects/-data-agents-router/memory/beszel.md",
           "# Beszel\n- 2026-11-24 登录账号改成 owner@example.com，hub 在 fhy-center。\n")
    _write(home / "router/workspace/notes/device.md", "# 设备\nMac 走 fhy-mac 别名，免密直通。\n")
    sessions = home / "router/sessions"
    _session(sessions / "a.jsonl", "微信对话 · 2026-12-11", [
        ("user", "我的手机上有一个Gestaltx这个软件好像可以签名", "2026-12-11T13:25:02+00:00"),
        ("assistant", "GestaltX 不是签名工具，它改 MobileGestalt。\n[hop0 actions] [{\"tool\": \"x\"}]",
         "2026-12-11T13:25:30+00:00"),
    ])
    _session(sessions / "noise.jsonl", "待决通知整理 · node5", [("user", "Gestaltx 噪声", "2026-12-11T00:00:00+00:00")])

    stats = mi.refresh()
    assert stats["updated"] >= 4

    hits = mi.search("Beszel 登录账号", log=False)
    assert hits and "owner@example.com" in hits[0]["text"] and hits[0]["source"] == "shared"

    gx = mi.search("GestaltX 是干嘛的", log=False)
    assert gx and gx[0]["source"] == "chat" and gx[0]["date"] == "2026-12-11"
    assert "hop0 actions" not in gx[0]["text"]
    assert all("噪声" not in h["text"] for h in gx)  # notification plumbing sessions are skipped

    got = mi.get(gx[0]["path"], 1, 5)
    assert "老大" in got["text"] and "GestaltX" in got["text"]
    with pytest.raises(ValueError):
        mi.get(str(home / "xiaor.yaml"))

    # Incremental: unchanged files are not re-chunked; changed files are.
    assert mi.refresh()["updated"] == 0
    time.sleep(0.01)
    _write(home / "router/workspace/notes/device.md", "# 设备\nECS 走代理 7890。\n")
    os.utime(home / "router/workspace/notes/device.md", None)
    assert mi.refresh()["updated"] == 1
    assert mi.search("fhy-mac 免密", log=False, refresh_first=False) == [] or \
        all("fhy-mac" not in h["text"] for h in mi.search("fhy-mac 免密", log=False, refresh_first=False))

    # Removed files drop out of the index.
    (home / "router/workspace/notes/device.md").unlink()
    assert mi.refresh()["removed"] == 1


def test_rules_from_sqlite_secret_redaction_and_recall_log(mi, tmp_path):
    state = tmp_path / "router/state"
    with sqlite3.connect(state / "router.sqlite") as c:
        c.execute("create table memory_notes(id integer primary key, rule text, source text, session text,"
                  " quote text, created integer, updated integer)")
        c.execute("insert into memory_notes values(6,'对用户的称谓改为老大','wechat','s','好，把称谓改成老大',0,1796982667)")
    secret = "sk-" + "fixture" * 4
    _write(tmp_path / "router/workspace/notes/keys.md", f"# 密钥\napi_key: {secret} 不要外泄\n")
    mi.refresh()
    hits = mi.search("称谓改成什么", log=True)
    assert hits[0]["source"] == "rules" and "老大" in hits[0]["text"]
    leak = mi.search("密钥 外泄", log=False, refresh_first=False)
    assert leak and secret not in leak[0]["text"] and "已脱敏" in leak[0]["text"]
    with sqlite3.connect(mi.index_path(state)) as c:
        assert c.execute("select count(*) from recall_log").fetchone()[0] == 1


def test_decay_prefers_recent_chat_but_not_rules(mi):
    import datetime as dt

    today = dt.date(2026, 12, 12)
    assert mi._decay("2026-12-12", "chat", today) == pytest.approx(1.0)
    assert mi._decay("2026-08-12", "chat", today) < 0.6
    assert mi._decay("2025-01-01", "rules", today) == 1.0


# ---------------------------------------------------------------- M2 daily notes

def test_daily_append_recent_and_memory_write(mi, tmp_path):
    import memory_daily as md

    assert md.append(["老大要求把称谓改成老大"], tag="对话", refs=["a.jsonl#L2-3"]) == 1
    assert md.append(["老大要求把称谓改成老大"], tag="对话", refs=["a.jsonl#L2-3"]) == 0  # idempotent
    path = md.daily_path()
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# ") and "〔对话〕老大要求把称谓改成老大（出处 a.jsonl#L2-3）" in text
    assert "出处" not in md.read_recent()  # citations are stripped from the prompt view

    assert md.memory_write("测试集泄漏红线长期有效", kind="long_term", origin="wechat", sid="wechat-owner",
                           user_text="以后严防测试集泄漏")["ok"]
    assert md.memory_write("后台自己想记的", kind="long_term", origin="wechat", sid="self-3", user_text="x")["ok"]
    body = path.read_text(encoding="utf-8")
    assert "〔长期〕以后严防测试集泄漏" in body and "〔候选〕后台自己想记的" in body
    secret = "sk-" + "fixture" * 4
    md.append([f"api_key: {secret}"], tag="小r记")
    assert secret not in path.read_text(encoding="utf-8")


def test_flush_uses_llm_notes_and_falls_back(mi, tmp_path, monkeypatch):
    import datetime as dt
    import memory_daily as md
    import xiaor_config as xc

    today = dt.datetime.now(xc.get_tz()).date().isoformat()
    stamp = dt.datetime.now(xc.get_tz()).isoformat()
    _session(tmp_path / "router/sessions/w.jsonl", "微信对话 · " + today, [
        ("user", "以后 ML 冒烟测试都放 dell-4080 上跑", stamp), ("assistant", "好的老大，记住了", stamp),
        ("user", "超算拉数据先压缩临时包再拉回", stamp), ("assistant", "明白", stamp),
    ])
    seen = {}

    def fake_llm(name, prompt, schema, **kw):
        seen["prompt"] = prompt
        ids = [int(x) for x in __import__("re").findall(r'"id": (\d+)', prompt)]
        return {"skipped_refs": ids[1:], "notes": [{"text": "老大定：ML 冒烟测试放 dell-4080", "refs": [ids[0]], "long_term": True}]}

    monkeypatch.setattr(md, "agy_json", fake_llm)
    res = md.flush(force=True)
    assert res["written"] == 1 and res["llm"] is True
    body = md.daily_path(today).read_text(encoding="utf-8")
    assert "〔长期〕老大定：ML 冒烟测试放 dell-4080（出处 w.jsonl#L" in body
    assert md.flush(force=True)["new"] == 0  # already flushed exchanges are not re-summarised

    _session(tmp_path / "router/sessions/w2.jsonl", "微信对话 · " + today, [
        ("user", "NAS 一号盘送去修了明天回来", stamp), ("assistant", "收到", stamp)])
    monkeypatch.setattr(md, "agy_json", lambda *a, **k: None)
    res = md.flush(force=True)
    assert res["llm"] is False and res["written"] == 1
    assert "NAS 一号盘送去修了明天回来 → 收到" in md.daily_path(today).read_text(encoding="utf-8")


def test_receipts_start_from_now_and_follow_releases(mi, tmp_path):
    import memory_daily as md

    state = tmp_path / "router/state"
    with sqlite3.connect(state / "router.sqlite") as c:
        c.execute("create table events(id integer primary key, source text, worker text, body text)")
        c.execute("insert into events values(1,'job:old','ml-train','旧任务结束')")
    rel = tmp_path / "router/evolve/releases.jsonl"
    _write(rel, json.dumps({"event": "promote", "sha": "v-old", "modules": ["a.py"]}) + "\n")
    assert md.receipts() == {"events": 0, "releases": 0}  # history is not replayed
    with sqlite3.connect(state / "router.sqlite") as c:
        c.execute("insert into events values(2,'job:new','ml-train','ml-train 任务 X 结束。\\n细节')")
        c.execute("insert into events values(3,'monitor:x','router','主机上线')")
    with rel.open("a") as fh:
        fh.write(json.dumps({"event": "rollback", "sha": "v-bad", "lkg": "v-old", "reason": "ping"}) + "\n")
    assert md.receipts() == {"events": 1, "releases": 1}
    body = md.daily_path().read_text(encoding="utf-8")
    assert "〔worker〕ml-train：ml-train 任务 X 结束。" in body and "〔回滚〕" in body and "主机上线" not in body


# ---------------------------------------------------------------- M3 hybrid fusion

def test_vector_hits_fuse_with_bm25_and_auto_recall(mi, tmp_path, monkeypatch):
    _write(tmp_path / "router/workspace/notes/a.md", "# 称谓\n老大要求以后都叫他老大。\n")
    _write(tmp_path / "router/workspace/notes/b.md", "# 超算\n下载数据先在超算上压缩成临时包。\n")
    mi.refresh()
    with sqlite3.connect(mi.index_path()) as c:
        ids = {Path(p).name: (i, h) for i, p, h in c.execute("select id,path,hash from chunks")}
    # A synonym query with no lexical overlap is answered purely by the vector side.
    monkeypatch.setattr(mi, "vector_hits", lambda q, k=80, **kw: [(ids["a.md"][0], 0.82, ids["a.md"][1]), (ids["b.md"][0], 0.30, ids["b.md"][1])])
    hits = mi.search("怎么称呼主人", log=False)
    assert hits[0]["path"].endswith("a.md") and hits[0]["vec"] == 0.82
    assert mi.auto_recall("嗨") == ""
    assert "a.md" in mi.auto_recall("我希望你怎么称呼我来着")
    monkeypatch.setattr(mi, "vector_hits", lambda *a, **k: [])
    assert mi.search("压缩 临时包", log=False)[0]["path"].endswith("b.md")


# ---------------------------------------------------------------- M4 dreaming

def _note(md, day, tag, text, line_ref="w.jsonl#L1-2"):
    md.append([text], tag=tag, day=day, stamp=False, refs=[line_ref])


def test_light_merges_repeats_and_deep_shadow_then_promote(mi, tmp_path, monkeypatch):
    import datetime as dt
    import memory_daily as md
    import memory_dream as dr
    import xiaor_config as xc

    today = dt.datetime.now(xc.get_tz()).date()
    d0, d1 = (today - dt.timedelta(days=1)).isoformat(), today.isoformat()
    _note(md, d0, "对话", "老大要求 ML 冒烟测试一律放在 dell-4080 工位上跑")
    _note(md, d1, "对话", "老大要求 ML 冒烟测试一律放在 dell-4080 工位上跑")
    _note(md, d1, "长期", "称谓从主人改为老大")
    _note(md, d1, "对话", "今天天气不错随便聊聊")
    dr.ensure_layout()
    out = dr.light()
    assert out["new"] == 3 and out["merged"] == 1

    def fake(name, prompt, schema, **kw):
        if name == "memory-dream-rem":
            return {"tags": [], "themes": ["偏好/称谓"], "conflicts": []}
        cands = json.loads(prompt.split("=== 候选 ===\n", 1)[1])
        return {"ops": [{"op": "add", "section": "长期约定与偏好", "text": c["text"], "replaces": "",
                         "candidate_ids": [c["id"]]} for c in cands]}

    monkeypatch.setattr(md, "agy_json", fake)
    monkeypatch.setattr(dr.md, "agy_json", fake)
    with sqlite3.connect(mi.index_path()) as c:  # pretend searches surfaced the repeated note
        c.execute("update staged set hits=3, rel_sum=2.4, queries=? where text like '%dell-4080%'",
                  (json.dumps(["冒烟测试放哪", "4080 跑什么", "工位用途"]),))
    deep = dr.deep(rem_out={"conflicts": []})
    assert "影子模式" in deep["mode"] and deep["passed"] == 2  # explicit + repeated; chit-chat gated out
    assert dr.memory_entries() == []  # shadow: nothing written yet
    assert "称谓从主人改为老大" in dr.paths()["candidates"].read_text(encoding="utf-8")

    cfg = dr.paths()["config"]
    cfg.write_text(json.dumps({**mi.DEFAULT_CONFIG, "shadow": False}), encoding="utf-8")
    deep = dr.deep(rem_out={"conflicts": []})
    entries = dr.memory_entries()
    assert deep["mode"] == "正式晋升" and len(entries) == 2
    assert all(e.startswith("- 20") and "（来源 daily/" in e for e in entries)
    assert dr.deep(rem_out={})["passed"] == 0  # promoted items are not promoted twice

    assert dr.forget("称谓从主人改为老大")["removed"] == 1
    assert len(dr.memory_entries()) == 1
    _note(md, d1, "长期", "称谓从主人改为老大（再说一遍）")
    dr.light()
    assert all("称谓" not in s["text"] for s in dr.score_items(dr._connect()))


def test_apply_ops_validation_loss_fence_and_demote(mi, tmp_path):
    import memory_dream as dr

    dr.ensure_layout()
    old = dr._render({"关键决定": ["- 2026-12-01 旧决定 A", "- 2026-12-02 旧决定 B"]})
    cands = {7: {"days": ["2026-12-12"], "path": "/x/daily/2026-12-12.md", "line": 4, "text": "t"}}
    ops = [{"op": "replace", "section": "关键决定", "text": "新决定替代 A", "replaces": "- 2026-12-01 旧决定 A",
            "candidate_ids": [7]},
           {"op": "replace", "section": "关键决定", "text": "瞎替代", "replaces": "- 不存在的行", "candidate_ids": [7]},
           {"op": "add", "section": "其他", "text": "无出处", "replaces": "", "candidate_ids": [99]}]
    new, applied, replaced = dr.apply_ops(old, ops, cands, "2026-12-12")
    assert len(applied) == 1 and replaced == ["- 2026-12-01 旧决定 A"] and "替代旧项" in new
    assert dr.loss_ok(["- a", "- b", "- c", "- d", "- e", "- f", "- g"], "- a\n- b\n- c\n- d\n- e\n- f\n")
    assert not dr.loss_ok(["- a", "- b"], "- a\n")
    big = dr._render({"其他": [f"- 2026-{10 + i // 28}-{i % 28 + 1:02d} " + "很长的条目" * 30 for i in range(50)]})
    trimmed, moved = dr.demote_overflow(big, None, "2026-12-12")
    assert len(trimmed) <= dr.MEMORY_MAX_CHARS and moved and moved[0].startswith("- 2026-10-01")
    assert not (mi.memory_dir() / "topics" / "归档-长期记忆.md").exists()


def test_morning_summary_and_status(mi, tmp_path, monkeypatch):
    import memory_dream as dr

    monkeypatch.setattr(dr.md, "agy_json", lambda *a, **k: None)
    dr.run(use_llm=False)
    assert "梦境日记" in dr.paths()["dreams"].read_text(encoding="utf-8")
    assert dr.morning_summary().startswith("昨晚记忆整理")
    st = dr.status()
    assert st["shadow_nights_total"] == dr.SHADOW_NIGHTS and st["last_dream"]


# ---------------------------------------------------------------- M5 evaluation

def test_weekly_eval_proposes_better_params(mi, tmp_path, monkeypatch):
    import memory_dream as dr

    dr.ensure_layout()
    for i in range(6):
        _write(tmp_path / f"router/workspace/notes/n{i}.md", f"# 记录{i}\n关键词甲乙丙{i} 的配置在路径 /opt/x{i}。\n")
    mi.refresh()
    dr.paths()["memory"].write_text(dr._render({"其他": [f"- 2026-12-12 关键词甲乙丙{i} 的配置在路径 /opt/x{i}"
                                                     for i in range(6)]}), encoding="utf-8")

    mi.refresh()

    def fake(name, prompt, schema, **kw):
        return {"items": [{"id": i, "question": f"甲乙丙{i} 配置在哪", "expect": f"/opt/x{i}"} for i in range(6)]}

    monkeypatch.setattr(dr.md, "agy_json", fake)
    calls = []
    real = mi.search

    def spy(q, **kw):
        calls.append(kw.get("conf", {}).get("vec_weight"))
        return real(q, **kw)

    monkeypatch.setattr(dr.mi, "search", spy)
    out = dr.evaluate(force=True)
    assert out["ran"] and out["questions"] == 6 and out["current"]["hit@6"] == 1.0
    assert len(set(calls)) >= 3  # parameter grid was explored
    assert dr.evaluate()["ran"] is False  # weekly cadence
    mi.record_feedback("你忘了我之前说过的", "wechat")
    with sqlite3.connect(mi.index_path()) as c:
        assert c.execute("select count(*) from feedback").fetchone()[0] == 1


def test_failed_replace_is_noop_and_add_preserves_prose(mi):
    import memory_dream as dr

    day = "2026-12-12"
    target = "- 旧条目"
    cand = {3: {"text": "长期决定以红色标记异常状态", "path": f"/tmp/{day}.md", "line": 2, "days": [day]}}
    duplicate = f"- {day} {cand[3]['text']}（替代旧项；来源 daily/{day}.md#L2）"
    original = f"# 人工标题\n说明段落\n## 其他\n{target}\n  人工续行\n{duplicate}\n"
    op = {"op": "replace", "candidate_ids": [3], "text": cand[3]["text"], "replaces": target}
    for ops in ([], [op]):
        assert dr.apply_ops(original, ops, cand, day) == (original, [], [])
    new, applied, _ = dr.apply_ops(original, [dict(op, op="add", text="北站发车时间另行约定")], cand, day)
    assert applied and original in new
    assert not dr.loss_ok(["- " + str(i) for i in range(10)], "\n".join("- " + str(i) for i in range(9)), [])


def test_light_and_flush_preserve_corrections_and_retry(mi, tmp_path, monkeypatch):
    import memory_daily as md
    import memory_dream as dr

    day = dr._today().isoformat()
    decisions = ["归档完成后自动删除节点甲的目录", "归档完成后禁止自动删除节点甲的目录",
                 "归档完成后禁止自动删除节点乙的目录", "归档完成后保留节点乙的目录30天",
                 "归档完成后保留节点乙的目录31天"]
    session = tmp_path / "router/sessions/decisions.jsonl"
    _session(session, "微信对话", [("user", s, day + "T12:00:00+08:00") for s in decisions])
    monkeypatch.setattr(md, "agy_json", lambda *a, **k: {"notes": [{"text": "无效引用", "refs": [-1]}]})
    assert md.flush(force=True)["retry"]

    def extract(name, prompt, schema, **kwargs):
        items = json.loads(prompt[len(md.FLUSH_PROMPT):])
        assert len(items) == len(decisions)
        return {"notes": [{"text": s, "refs": [r["id"]], "long_term": i > 0}
                          for i, (s, r) in enumerate(zip(decisions, items))]}

    monkeypatch.setattr(md, "agy_json", extract)
    assert md.flush(force=True)["llm"]
    assert md.flush(force=True)["new"] == 0
    dr.light()
    with dr._connect() as conn:
        claims = dict(conn.execute("select text,explicit from staged where status='staged'"))
    assert claims == {s: int(i > 0) for i, s in enumerate(decisions)}


def test_deep_rechecks_owner_veto_during_inference(mi, monkeypatch):
    import memory_daily as md
    import memory_dream as dr
    from concurrent.futures import ThreadPoolExecutor

    p = dr.ensure_layout()
    p["config"].write_text('{"shadow":false}')
    p["memory"].write_text("# 人工\n说明\n## 其他\n- 保留归档结果直到年底\n")
    md.append(["保留归档结果直到年底"], tag="长期", stamp=False)
    dr.light()
    monkeypatch.setattr(dr, "git_snapshot", lambda *args: None)

    def infer(name, prompt, schema, **kwargs):
        cand = json.loads(prompt.split("=== 候选 ===\n")[1])[0]
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(dr.forget, "归档").result(timeout=5)["removed"] == 1
        return {"ops": [{"op": "add", "candidate_ids": [cand["id"]], "text": cand["text"]}]}

    monkeypatch.setattr(md, "agy_json", infer)
    assert dr.deep()["applied"] == []
    assert p["memory"].read_text() == "# 人工\n说明\n## 其他\n"
    assert dr._is_vetoed("今后应一直保留归档结果", dr.load_vetoed())


def test_shadow_overflow_and_skip_fairness(mi, monkeypatch):
    import memory_daily as md
    import memory_dream as dr

    p = dr.ensure_layout()
    original = dr._render({"其他": [f"- 2026-01-{i:02d} " + "原始记忆" * 75 for i in range(1, 21)]})
    p["memory"].write_text(original)
    for n in range(7):
        md.append([f"工位机器编号{n}保留独立记录"], tag="长期", stamp=False)
    dr.light()
    batches = []

    def model(name, prompt, schema, **kwargs):
        batch = json.loads(prompt.split("=== 候选 ===\n")[1])
        batches.append([r["id"] for r in batch])
        return {"ops": [{"op": "skip" if len(batches) == 1 else "add",
                         "text": r["text"], "candidate_ids": [r["id"]]} for r in batch]}

    monkeypatch.setattr(md, "agy_json", model)
    dr.deep()
    result = dr.deep()
    assert len(batches[0]) == 6 and batches[1][0] not in batches[0]
    assert result["demoted"] > 0 and result["applied"]
    assert p["memory"].read_text() == original
    assert not (p["base"] / "topics/归档-长期记忆.md").exists()


def test_path_swap_redaction_and_citations(mi, tmp_path):
    outside = _write(tmp_path / "private.md", "单独凭据")
    note = _write(tmp_path / "router/workspace/notes/source.md", "原文")
    link = note.with_name("link.md")
    link.symlink_to(outside)
    mi.refresh()
    assert not mi.search("单独凭据", log=False)
    note.unlink()
    note.symlink_to(outside)
    with pytest.raises(ValueError):
        mi.get(str(note))

    marker = "PRIVATE" + " KEY"
    pem = f"-----BEGIN {marker}-----\n" + "sensitive_body\n" * 100 + f"-----END {marker}-----"
    chunks = mi.chunk_markdown("前面\n" + pem + "\n后面")
    assert "sensitive_body" not in str(chunks) and "后面" in str(chunks)
    assert all(c["start"] == c["end"] == 1 for c in mi.chunk_markdown("长" * 1500))
    with mi.connect(mi.index_path()) as c:
        c.execute("insert into docs values('db:test','rules',0,0,'')")
        mi._insert_chunks(c, "db:test", "rules", [
            {"start": 1, "end": 1, "text": "旧行"}, {"start": 99, "end": 99, "text": "新行"}], "")
    assert mi.get("db:test", 99, 99)["text"] == "新行"


def test_one_vector_hash_floor_and_online_snapshot(mi, tmp_path, monkeypatch):
    doc = _write(tmp_path / "router/workspace/notes/v.md", "# 注释\n唯一正文。")
    mi.refresh()
    with mi.connect(mi.index_path()) as c:
        cid, digest = c.execute("select id,hash from chunks").fetchone()
        c.execute("update meta set v='0' where k='last_refresh'")
    monkeypatch.setattr(mi, "ensure_fresh", lambda **kw: pytest.fail("online refresh"))
    for sim, h, found in ((0.95, digest, True), (0.05, digest, False), (0.95, "stale", False)):
        monkeypatch.setattr(mi, "vector_hits", lambda *a, **k: [(cid, sim, h)])
        assert bool(mi.auto_recall("meaning entirely different")) == found
    with mi.connect(mi.index_path()) as c:
        refs = json.loads(c.execute("select chunk_refs from recall_log").fetchone()[0])
    assert refs == [[str(doc), digest, 2, 2]]


def test_memvec_search_pins_ids_matrix_and_hashes(monkeypatch):
    import runpy
    import sys
    from types import SimpleNamespace

    for name in ("numpy", "onnxruntime", "tokenizers"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(Tokenizer=object))
    store_cls = runpy.run_path(str(ROUTER.parent / "control-plane/memvec-server"))["Store"]
    store = object.__new__(store_cls)
    store.snap = ((12,), "old-matrix", ("first-hash",))
    store.loaded_at = time.time()

    def swap(*args):
        store.snap = ((), "new-matrix", ())
        return [1]

    def nearest(matrix, query, k):
        assert matrix == "old-matrix"
        return [(0, 0.9)]

    store.emb = SimpleNamespace(embed=swap)
    monkeypatch.setitem(store.search.__globals__, "nearest", nearest)
    assert store.search("词", 1) == [[12, 0.9, "first-hash"]]


def test_flush_claim_cross_day_and_internal_sender(mi, tmp_path, monkeypatch):
    import datetime as dt
    import memory_daily as md
    import memory_dream as dr
    import person_store

    today = dr._today()
    directory = tmp_path / "router/sessions"
    for i in range(2):
        stamp = (today - dt.timedelta(days=i)).isoformat() + "T12:00:00+08:00"
        _session(directory / f"{i}.jsonl", "微信对话", [("user", "跨日重复的相同约定", stamp)])
    _session(directory / "worker.jsonl", "小 r 读汇报 · E2", [("user", "来自工单的约定", stamp)])
    dr.ensure_layout()
    with md.file_lock(mi.memory_dir() / ".flush.lock"):
        assert md.flush(force=True)["busy"]

    def infer(name, prompt, schema, **kwargs):
        rows = json.loads(prompt[len(md.FLUSH_PROMPT):])
        return {"notes": [{"text": r["text"], "refs": [r["id"]], "long_term": True} for r in rows]}

    monkeypatch.setattr(md, "agy_json", infer)
    assert md.flush(force=True)["written"] == 3
    assert "〔对话〕会话输入" in md.daily_path(stamp[:10]).read_text()
    assert "会话输入" in mi.get(str(directory / "worker.jsonl"))["text"]
    assert all("跨日重复" in md.daily_path((today - dt.timedelta(days=i)).isoformat()).read_text() for i in range(2))
    state = tmp_path / "router/state/router.sqlite"
    with sqlite3.connect(state) as c:
        c.execute("create table memory_notes(id integer primary key,rule text,quote text,updated integer)")
        c.execute("insert into memory_notes values(1,'偏好红色提醒','我喜欢红色提醒',1)")
    person_store.veto_entry(tmp_path, "偏好红色提醒")
    mi.refresh()
    assert not mi.search("红色提醒", scope="rules")


def test_eval_tracks_target_and_writes_proposed_runtime_config(mi, monkeypatch):
    import memory_dream as dr
    import evolve_client

    p = dr.ensure_layout()
    p["memory"].write_text("".join(f"- 条目{i}确认\n" for i in range(5)))
    monkeypatch.setattr(dr.md, "agy_json", lambda *a, **kw: {"items": [
        {"id": i, "expect": f"条目{i}", "question": str(i)} for i in range(5)]})

    def search(q, conf, **kw):
        path = str(p["memory"]) if conf["vec_weight"] == 0.5 else "another.md"
        return [{"text": f"条目{q}", "path": path, "lines": f"{int(q)+1}-{int(q)+1}"}]

    monkeypatch.setattr(mi, "search", search)
    called = []
    monkeypatch.setattr(evolve_client, "submit_proposal", lambda *a, **kw: called.append((a, kw)))
    result = dr.evaluate(force=True)
    assert result["current"]["hit@3"] == 0 and result["best"]["hit@3"] == 1
    assert not called, "runtime memory_config tuning must not submit code proposals"
    assert p["proposed"].is_file()
    assert json.loads(p["proposed"].read_text(encoding="utf-8"))["vec_weight"] == 0.5
    assert "config.proposed.json" in result["proposal"]
    with dr._connect() as c:
        saved = json.loads(mi._meta(c, "eval_last_result"))
        assert saved["proposal_result"]["mode"] == "runtime_config_pending_owner"


def test_partial_flush_only_acknowledges_handled_events(mi, tmp_path, monkeypatch):
    import memory_daily as md
    import memory_dream as dr

    stamp = dr._today().isoformat() + "T12:00:00+08:00"
    _session(tmp_path / "router/sessions/long.jsonl", "微信对话", [
        ("user", "甲" * 1700 + "末尾更正为周四", stamp),
        ("user", "另一个独立事项", stamp)])
    batches = []

    def summarize(name, prompt, schema, **kw):
        rows = json.loads(prompt[len(md.FLUSH_PROMPT):])
        batches.append(rows)
        if len(batches) == 1:
            return {"skipped_refs": [rows[0]["id"]], "notes": []}
        return {"skipped_refs": [r["id"] for r in rows], "notes": []}

    monkeypatch.setattr(md, "agy_json", summarize)
    assert md.flush(force=True)["incomplete"] == 2
    assert md.flush(force=True)["remaining"] == 0
    assert all(len(r["text"]) <= 1600 for r in batches[0])
    assert any("末尾更正为周四" in r["text"] for r in batches[1])
    assert batches[0][0]["id"] not in {r["id"] for r in batches[1]}


def test_memory_agy_json_uses_xiaor_bg_lane_and_lock_wait(mi, tmp_path, monkeypatch):
    import memory_daily as md
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_agy = bin_dir / "agy-task"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(md.xc, "resolve_path", lambda cfg, key, default="": bin_dir)
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw.get("timeout")))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "data": {"x": 1}}\n', stderr="")

    monkeypatch.setattr(md.subprocess, "run", fake_run)
    assert md.agy_json("memory-dream-deep", "hello", {"type": "object"}, lock_wait=600) == {"x": 1}
    cmd, to = seen[0]
    assert cmd[cmd.index("--lane") + 1] == "xiaor-bg"
    assert cmd[cmd.index("--lock-wait") + 1] == "600"
    assert to >= 240 + 600
