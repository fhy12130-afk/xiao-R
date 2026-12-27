"""Offline regression tests for the nightly memory and proposal pipeline."""
import datetime as dt
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import evolve_inspector as inspector
import memory_daily as daily
import memory_dream as dream
import memory_index as index
import person_store as person


class TempHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = index.state_dir(home=self.home)


class DreamTests(TempHome):
    body = "教育邮箱使用旧代理端口"
    old = f"- 2026-12-01 {body}（来源 daily/2026-12-01.md#L2）"
    new = "教育邮箱已改用新的代理端口"

    def setUp(self):
        super().setUp()
        self.today = dt.date(2026, 12, 27)
        clock = patch.object(dream, "_today", return_value=self.today)
        clock.start()
        self.addCleanup(clock.stop)
        self.paths = dream.paths(self.home)
        self.paths["archive"].mkdir(parents=True)
        self.paths["config"].write_text('{"shadow": false}', encoding="utf-8")
        self.rules = [f"- 2026-11-01 其他项目的长期规则 {i}" for i in range(6)]
        memory = dream._render({"项目与配置": [self.old], "长期约定与偏好": self.rules})
        self.paths["memory"].write_text(memory, encoding="utf-8")

    def stage(self, texts, tag="长期"):
        daily.append(texts, tag=tag, day=self.today.isoformat(), home=self.home, stamp=False)
        dream.light(home=self.home)

    def replacement(self, target, cid=1):
        return {"op": "replace", "section": "项目与配置", "text": self.new,
                "candidate_ids": [cid], "replaces": target}

    def test_rem_brings_lower_ranked_candidate_to_deep_and_archives_real_line(self):
        self.stage([f"常规项目决定编号 {i}" for i in range(7)] + [self.new])
        with closing(dream._connect(self.state)) as conn, conn:
            conn.execute("update staged set freq=5 where id<=6")
        conflict = {"memory_line": self.old, "candidate_ids": [8, 8, 999], "note": "代理配置有更新"}
        with patch.object(daily, "agy_json", return_value={"conflicts": [conflict]}) as model:
            rem = dream.rem(home=self.home)
        _, prompt, schema = model.call_args.args
        self.assertIn("candidate_ids", prompt)
        spec = schema["properties"]["conflicts"]["items"]
        self.assertIn("candidate_ids", spec["properties"])
        self.assertNotIn("candidate_ids", spec["required"])
        self.assertEqual(rem["conflicts"][0]["candidate_ids"], [8])

        def edit(name, prompt, schema, **kwargs):
            batch = json.loads(prompt.split("=== 候选 ===\n")[1])
            self.assertEqual([row["id"] for row in batch], [1, 2, 3, 4, 5, 6, 8])
            self.assertTrue(batch[-1]["conflict_hint"])
            return {"ops": [self.replacement(self.body, batch[-1]["id"])]}

        with patch.object(daily, "agy_json", side_effect=edit):
            result = dream.deep(home=self.home, rem_out=rem)
        self.assertEqual(result["replaced"], [self.old])
        entries = dream.memory_entries(self.home)
        self.assertEqual(len(entries), 7)
        self.assertTrue(set(self.rules).issubset(entries))
        self.assertIn(self.new + "（替代旧项；来源 daily/2026-12-27.md#L", "\n".join(entries))
        archive = self.paths["archive"] / "2026-12.md"
        self.assertEqual(archive.read_text(encoding="utf-8"), self.old + "\n")
        with closing(dream._connect(self.state)) as conn:
            self.assertEqual(conn.execute("select status from staged where id=8").fetchone()[0], "promoted")

    def test_legacy_ids_text_hints_gate_checks_and_four_extra_slots(self):
        self.stage([f"常规项目决定编号 {i}" for i in range(6)] + ["禁止再提交这个配置", "旧笔记已被清除"]
                   + [f"工作区同步策略编号 {i}" for i in range(5)])
        self.stage(["今天随口一提的事情"], tag="对话")
        self.paths["vetoed"].write_text("- 禁止再提交这个配置\n", encoding="utf-8")
        with closing(dream._connect(self.state)) as conn, conn:
            conn.execute("update staged set hits=1, rel_sum=1.0-id*0.01")
            conn.execute("update staged set path=? where id=8", (str(self.home / "missing.md"),))
        conflicts = [{"candidate_id": 9, "note": "配置有更新", "memory_line": self.old},
                     {"candidate_ids": [1, 7, 8, 9, 14, 999]}, {"note": "候选 10、#11"},
                     "candidate_id=12", "候选 13"]
        with patch.object(daily, "agy_json", return_value={"ops": []}) as model:
            result = dream.deep(home=self.home, rem_out={"conflicts": conflicts})
        batch = json.loads(model.call_args.args[1].split("=== 候选 ===\n")[1])
        self.assertEqual(result["passed"], 10)
        self.assertEqual([row["id"] for row in batch], [1, 2, 3, 4, 5, 6, 9, 10, 11, 12])
        self.assertEqual([row["id"] for row in batch if row.get("conflict_hint")], [1, 9, 10, 11, 12])

    def test_conflict_ids_ignore_quantities_dates_and_bare_numbers(self):
        note = "配额从 80 提高到 120，6 小时冷却，2026-12-27 生效"
        self.assertEqual(dream._conflict_ids({"candidate_id": 905, "candidate_ids": [905, 956],
                                              "note": note, "memory_line": self.old}), [905, 956])
        self.assertEqual(dream._conflict_ids({"candidate_id": 905, "note": "旧工单 #120"}), [905])
        for conflict in (note, "80", {"note": note}, {"candidate_ids": [], "note": note}):
            with self.subTest(conflict=conflict):
                self.assertEqual(dream._conflict_ids(conflict), [])
        self.assertEqual(dream._conflict_ids({"note": "候选 #905、#956、candidate id: 1465，" + note}),
                         [905, 956, 1465])

    def test_ordinary_numbers_cannot_add_or_flag_real_candidates_in_deep(self):
        self.stage([f"项目配置决定 {i}" for i in range(9)])
        note = "每日 7 次调整到 8 次，6 小时冷却"
        conflict = {"memory_line": self.old, "candidate_id": 9, "note": note}
        with patch.object(daily, "agy_json", return_value={"conflicts": [conflict]}):
            rem = dream.rem(home=self.home)
        with patch.object(daily, "agy_json", return_value={"ops": []}) as model:
            dream.deep(home=self.home, rem_out=rem)
        batch = json.loads(model.call_args.args[1].split("=== 候选 ===\n")[1])
        self.assertEqual([row["id"] for row in batch], [1, 2, 3, 4, 5, 6, 9])
        self.assertEqual([row["id"] for row in batch if row["conflict_hint"]], [9])

    def test_replace_requires_unique_body_and_prefers_literal_line(self):
        cand = {1: {"path": "2026-12-27.md", "line": 3, "days": []}}
        other = f"- 2026-12-02 {self.body}（替代旧项；来源 daily/2026-12-02.md#L9）"

        def apply(current, target):
            return dream.apply_ops(current, [self.replacement(target)], cand, self.today.isoformat())

        for target in (self.body, "- " + self.body):
            with self.subTest(target=target):
                self.assertEqual(apply(other + "\n", target)[2], [other])
        both = f"{self.old}\n{other}\n"
        for target in (self.body, "教育邮箱", "无对应条目", ""):
            with self.subTest(target=target):
                self.assertEqual(apply(both, target), (both, [], []))
        duplicate = f"{self.old}\n{self.old}\n"
        self.assertEqual(apply(duplicate, self.body), (duplicate, [], []))
        updated, _, replaced = apply(both, self.old)
        self.assertEqual(replaced, [self.old])
        self.assertIn(other, updated)

    def test_dated_or_cited_references_require_an_exact_original_line(self):
        cand = {1: {"path": "2026-12-27.md", "line": 3, "days": []}}
        current = self.old + "\n"
        for target in ("2026-12-01 " + self.body, "- 2026-12-01 " + self.body,
                       self.old.replace("12-01", "12-02"), self.old.replace("#L2", "#L99"),
                       self.body + "（来源 daily/2026-12-01.md#L2）",
                       self.body + "（替代旧项；来源 daily/2026-12-01.md#L2）"):
            with self.subTest(target=target):
                result = dream.apply_ops(current, [self.replacement(target)], cand, self.today.isoformat())
                self.assertEqual(result, (current, [], []))

    def test_repeated_replace_cannot_consume_another_original_with_the_same_body(self):
        other = f"- 2026-12-02 {self.body}（来源 daily/2026-12-02.md#L7）"
        current = f"{self.old}\n{other}\n"
        cands = {i: {"path": "2026-12-27.md", "line": i, "days": []} for i in (1, 2)}
        first = self.replacement(self.old)
        second = dict(self.replacement(self.old, 2), text="第二次尝试改动邮箱代理")
        new, applied, replaced = dream.apply_ops(current, [first, second], cands, self.today.isoformat())
        self.assertEqual(replaced, [self.old])
        self.assertEqual([op["ids"] for op in applied], [[1]])
        self.assertEqual(new.splitlines(), [applied[0]["line"], other])

    def test_same_batch_writes_are_never_replace_targets(self):
        cand = {1: {"path": "2026-12-27.md", "line": 3, "days": []}}
        today = self.today.isoformat()
        for kind in ("replace", "add"):
            with self.subTest(kind=kind):
                first = dict(self.replacement(self.old), op=kind)
                expected = dream.apply_ops(self.old + "\n", [first], cand, today)
                second = dict(self.replacement(self.new), text="本批次再次变更的新端口")
                self.assertEqual(dream.apply_ops(self.old + "\n", [first, second], cand, today), expected)

    def test_only_a_successful_replace_consumes_an_original(self):
        other = "- 2026-11-30 保留邮箱转发配置"
        first = dict(self.replacement(self.old), text="保留邮箱转发配置")
        cand = {1: {"path": "2026-12-27.md", "line": 3, "days": []}}
        new, applied, replaced = dream.apply_ops(f"{self.old}\n{other}\n", [first, self.replacement(self.body)],
                                                 cand, self.today.isoformat())
        self.assertEqual(replaced, [self.old])
        self.assertEqual(len(applied), 1)
        self.assertIn(self.new, new)
        self.assertIn(other, new)

    def test_unique_body_cannot_bypass_loss_fence(self):
        self.paths["memory"].write_text(self.old + "\n", encoding="utf-8")
        self.stage([self.new])
        with patch.object(daily, "agy_json", return_value={"ops": [self.replacement(self.body)]}):
            result = dream.deep(home=self.home)
        self.assertIn("损失围栏", result["error"])
        self.assertEqual(dream.memory_entries(self.home), [self.old])
        self.assertFalse(list(self.paths["archive"].iterdir()))
        self.assertEqual(dream.status(home=self.home)["staged"], {"staged": 1})

    def test_light_expires_only_stale_or_repeatedly_skipped_implicit_candidates(self):
        rows = [(1, 31, 0, "staged"), (2, 0, 0, "staged"), (3, 31, 1, "staged"),
                (4, 30, 0, "staged"), (5, 60, 0, "promoted"), (6, 60, 0, "vetoed")]
        with closing(dream._connect(self.state)) as conn, conn:
            conn.executemany("insert into staged(id,text,last_date,explicit,status) values(?,?,?,?,?)", [
                (i, f"候选记录 {i}", (self.today - dt.timedelta(days=age)).isoformat(), explicit, status)
                for i, age, explicit, status in rows])
            conn.executemany("insert into candidate_reviews values(?,0,?)", [(2, 3), (3, 4), (4, 2)])
        self.assertEqual(dream.light(home=self.home)["expired"], 2)
        self.assertEqual(dream.light(home=self.home)["expired"], 0)
        with closing(dream._connect(self.state)) as conn:
            self.assertEqual(dict(conn.execute("select id,status from staged")),
                             {1: "expired", 2: "expired", 3: "staged", 4: "staged", 5: "promoted", 6: "vetoed"})

    def test_duplicate_skips_in_one_model_response_count_as_one_review(self):
        daily.append([self.new], tag="对话", day="2026-12-26", home=self.home, stamp=False)
        self.stage([self.new], tag="对话")
        with closing(dream._connect(self.state)) as conn, conn:
            conn.execute("update staged set hits=1, rel_sum=1, freq=4 where status='staged'")
        skip = {"op": "skip", "candidate_ids": [1, 1]}
        with patch.object(daily, "agy_json", return_value={"ops": [skip, skip]}):
            for expired in (0, 0, 1):
                self.assertEqual(dream.deep(home=self.home)["passed"], 1)
                self.assertEqual(dream.light(home=self.home)["expired"], expired)
        self.assertEqual(dream.status(home=self.home)["staged"], {"expired": 1, "merged": 1})


class RetrievalTests(TempHome):
    query = "教育 邮箱 代理 端口"

    def seed(self, noise, authority_text, count=120):
        with closing(index.connect(index.index_path(self.state))) as conn, conn:
            for source in noise:
                for i in range(count):
                    chunk = {"text": f"{self.query} {source}{i}"}
                    index._insert_chunks(conn, f"{source}/{i}", source, [chunk], "")
            for source, path in (("memory", "MEMORY.md"), ("daily", "daily/notes.md"), ("rules", "db:rules")):
                chunk = {"text": f"{authority_text} {source} 配置"}
                index._insert_chunks(conn, path, source, [chunk], "")
            return [(cid, 0.7, digest) for cid, digest in conn.execute("select id,hash from chunks limit 80")]

    def search(self, query, **options):
        return index.search(query, home=self.home, log=False, refresh_first=False, **options)

    def test_mixed_noisy_sources_do_not_displace_relevant_memory_and_daily(self):
        # The first raw source alone exceeds the initial BM25 candidate limit.
        vectors = self.seed(["chat", "workspace"], "教育 邮箱 代理", count=320)
        with patch.object(index, "vector_hits", return_value=vectors):
            hits = self.search(self.query)
            raw = self.search("端口", scope=["chat", "workspace"])
        self.assertEqual(len(hits), 6)
        self.assertEqual([h["source"] for h in hits[:3]], ["memory", "rules", "daily"])
        self.assertEqual(hits[0]["path"], "MEMORY.md")
        self.assertCountEqual([h["source"] for h in raw], ["chat"] * 3 + ["workspace"] * 3)

    def test_supplemental_bm25_hits_obey_scope_and_since(self):
        self.seed(["chat"], "教育 邮箱 代理", count=320)
        with closing(index.connect(index.index_path(self.state))) as conn, conn:
            conn.execute("update chunks set date='2026-11-30' where source='daily'")
        hits = self.search(self.query, scope=["chat", "daily", "rules"], since="2026-12-01", use_vectors=False)
        self.assertEqual([h["source"] for h in hits], ["rules"] + ["chat"] * 5)

    def test_quota_protects_lower_ranked_matches_and_backfills_in_score_order(self):
        for source in ("chat", "workspace"):
            with self.subTest(source=source):
                self.state = self.home / source
                self.seed([source], "教育")
                options = {"state": self.state, "use_vectors": False}
                hits = self.search(self.query, **options)
                self.assertEqual([h["source"] for h in hits], [source] * 3 + ["memory", "rules", "daily"])
                raw = self.search("端口", **options)
                self.assertEqual([h["source"] for h in raw], [source] * 6)
                self.assertEqual(raw, self.search("端口", scope=source, **options))
                self.assertEqual(raw, self.search("端口", scope=[source], **options))
                self.assertEqual(len({h["id"] for h in raw}), 6)

    def test_auto_recall_filters_before_quota_and_logs_only_the_backfilled_hits(self):
        self.seed(["chat"], "教育", count=8)
        with closing(index.connect(index.index_path(self.state))) as conn, conn:
            for source in ("dream", "archive"):
                index._insert_chunks(conn, f"{source}.md", source, [{"text": f"{self.query} {source}"}], "")
            refs = {cid: [path, digest, start, end] for cid, path, digest, start, end in conn.execute(
                "select id,path,hash,start_line,end_line from chunks where source='chat'")}
        unfiltered = self.search(self.query, use_vectors=False)
        self.assertIn("dream", [h["source"] for h in unfiltered])
        self.assertIn("archive", [h["source"] for h in unfiltered])
        self.assertTrue(any(h["score"] < 0.5 for h in unfiltered))
        expected = self.search(self.query, use_vectors=False, scope="chat")
        self.assertEqual(len(expected), 6)
        with patch.dict(os.environ, XIAOR_STATE_DIR=str(self.state), XIAOR_MEMVEC_DISABLE="1"), \
                patch.object(index, "load_config", return_value=dict(index.DEFAULT_CONFIG, auto_recall_threshold=0.5)):
            result = index.auto_recall(self.query, k=6)
        self.assertEqual(result, index.format_hits(expected))
        with closing(index.connect(index.index_path(self.state))) as conn:
            log, = conn.execute("select chunk_ids,chunk_refs,top_score from recall_log")
        self.assertEqual(json.loads(log["chunk_ids"]), [h["id"] for h in expected])
        self.assertEqual(json.loads(log["chunk_refs"]), [refs[h["id"]] for h in expected])
        self.assertEqual(log["top_score"], expected[0]["score"])

    def test_excluded_vector_sources_and_score_floor_also_apply_to_single_scope(self):
        with closing(index.connect(index.index_path(self.state))) as conn, conn:
            for source in ("dream", "memory"):
                index._insert_chunks(conn, source + ".md", source, [{"text": source}], "")
            vectors = [(cid, 0.99 if source == "dream" else 0.7, digest)
                       for cid, source, digest in conn.execute("select id,source,hash from chunks")]
        with patch.object(index, "vector_hits", return_value=vectors):
            hits = self.search("语义改写", exclude_sources={"dream"}, min_score=0.5)
            self.assertEqual([h["source"] for h in hits], ["memory"])
            self.assertEqual(self.search("语义改写", scope="dream", exclude_sources=("dream",)), [])
            self.assertEqual(self.search("语义改写", scope="memory", min_score=1.0), [])


class ProfileTests(TempHome):
    def test_short_display_label_never_replaces_an_unrelated_handwritten_preference(self):
        manual = "- 【工作】早晨统一安排当天的工作"
        profile = self.home / "router/person/profile.md"
        profile.parent.mkdir(parents=True)
        profile.write_text(f"# 主人稳定画像\n\n## 偏好\n{manual}\n", encoding="utf-8")
        subject = "工作ExcelSomething123456789年交付事项"
        for day, claim in (("2026-12-21", "每周五汇总表格"), ("2026-12-22", "每周一汇总表格")):
            person.record_observation(self.home, "wechat", claim, subject_key=subject, date_str=day,
                                      explicit=True, confidence=0.95)
            result = person.distill_observations(self.home, promote_explicit=True, today=day)
            self.assertEqual(result["promoted"] if day == "2026-12-21" else result["updated"], [claim])
            text = profile.read_text(encoding="utf-8")
            self.assertIn(manual, text.splitlines())
            self.assertEqual(text.count("- 【工作】"), 2)
            self.assertIn("- 【工作】" + claim, text)
            again = person.distill_observations(self.home, promote_explicit=True, today=day)
            self.assertEqual(again["promoted"] + again["updated"], [])
            self.assertEqual(profile.read_text(encoding="utf-8"), text)

    def test_short_subject_keeps_whole_words_and_balanced_parentheses(self):
        for title, expected in (
            ("小店(shop-ops)整体dubias部署规则按实际业务处理", "小店(shop-ops)整体dubias"),
            ("每日巡检报告推送时间和格式跟随server123调整", "每日巡检报告推送时间和格式跟随server123"),
            ("工作ExcelSomething123456789年交付事项", "工作"),
            ("开发协作（如涉及线上发布需要另行明确批准后才能操作）", "开发协作"),
            ("巡检提醒(工作日", "巡检提醒"),
            ("开发分工：仅在测试通过且正式上线后汇报结果", "开发分工"),
        ):
            with self.subTest(title=title):
                short = person._short_subject(title, title)
                self.assertEqual(short, expected)
                self.assertEqual(person._short_subject(short, title), short)
                self.assertEqual(person._short_subject(short), short)
                self.assertLessEqual(len(short), 24)

    def test_word_boundary_collision_does_not_swallow_a_distinct_preference(self):
        rows = [("工作ExcelSomething123456789年交付事项", "每周五汇总表格"),
                ("工作", "早晨统一安排当天的工作"), ("A" * 26, "有预算变化再提醒")]
        for subject, claim in rows:
            person.record_observation(self.home, "wechat", claim, subject_key=subject,
                                      explicit=True, confidence=0.95)
        person.distill_observations(self.home, promote_explicit=True)
        profile = self.home / "router/person/profile.md"
        first = profile.read_text(encoding="utf-8")
        for _, claim in rows:
            self.assertEqual(first.count(claim), 1)
        again = person.distill_observations(self.home, promote_explicit=True)
        self.assertEqual(again["promoted"] + again["updated"], [])
        self.assertEqual(profile.read_text(encoding="utf-8"), first)

    def test_synonymous_subjects_share_one_canonical_profile_entry(self):
        subjects = ["开发协作与汇报方式", "后台开发与改造任务不再汇报中间过程"]
        claim = "后台开发只报最终结果"
        for subject in subjects:
            person.record_observation(self.home, "wechat", claim, subject_key=subject,
                                      explicit=True, confidence=0.95)
        merge = Mock(return_value={"merges": [
            {"category": "偏好", "from_subject": s, "to_subject": "开发汇报方式"} for s in subjects]})
        person.distill_observations(self.home, promote_explicit=True, merge_fn=merge)
        instruction = merge.call_args.args[0]["instruction"]
        for phrase in ("同一维度", "汇报习惯", "巡检口径", "必须归并", "约束条件"):
            self.assertIn(phrase, instruction)
        profile = (self.home / "router/person/profile.md").read_text(encoding="utf-8")
        self.assertEqual(profile.count(claim), 1)
        self.assertIn("【开发汇报方式】" + claim, profile)


class InspectorTests(TempHome):
    def test_prompt_includes_pending_codes_without_treating_them_as_evidence(self):
        core = self.home / "router/core"
        core.mkdir(parents=True)
        (core / "memory_index.py").touch()
        inbox = self.home / "router/evolve/inbox"
        inbox.mkdir(parents=True)
        (inbox / "prior.md").write_text("inspector_code: pending_issue\n", encoding="utf-8")
        quote = "这条记忆已经重复提醒过了"
        item = {"code": "pending_issue", "kind": "memory_miss", "severity": "high",
                "title": "遗漏已有决定", "evidence_quote": quote, "diagnosis": "未查长期记忆",
                "expected_fix": "先检索历史决定", "acceptance": "历史决定出现在首轮结果",
                "modules": ["memory_index.py"]}
        other = dict(item, code="repeat_reminder", title="重复提醒", diagnosis="未核对提醒状态",
                     expected_fix="检查已发送记录", acceptance="相同提醒只发一次")
        model = Mock(return_value={"findings": [item, other, other,
                                                dict(item, code="invalid", evidence_quote="pending_issue")]})
        with patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user " + quote)):
            report = inspector.run_nightly_dialogue_inspection(
                self.home, usage_path=self.home / "usage.jsonl", llm_fn=model)
        prompt = model.call_args.args[0]
        for phrase in ("同一根因", "同一模块", "合并为一条", "最具代表性", "evidence_quote", "待处理 code pending_issue"):
            self.assertIn(phrase, prompt)
        self.assertEqual(report["rejected_ungrounded"], 1)
        existing, fresh = report["submitted"]
        self.assertTrue(existing["existing"])
        self.assertEqual(existing["id"], "prior")
        self.assertTrue(fresh["ok"])
        self.assertEqual(fresh["code"], "repeat_reminder")
        self.assertEqual(len(list(inbox.glob("*.md"))), 2)
        ticket = (inbox / (fresh["id"] + ".md")).read_text(encoding="utf-8")
        self.assertIn(quote, ticket)
