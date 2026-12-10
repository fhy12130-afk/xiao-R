"""内核：所有通道（CLI、Web、以后的微信）都只调用这里。

一句话进来的固定流程：读回 Obsidian 里的修改 → 命令 → 确认卡片的回复
→ 抽取（可能多条；明确要求的直接记，其余出确认卡片）→ 没抽到且是提问就从记忆里回答
→ 关心决策（要不要顺带提起）→ 到点的提醒。
所有入口都持有同一把锁：Web 的后台线程和请求线程不会同时改数据。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from . import answer, capabilities, commands, datatools, insights, pending, persona, render, vaultsync
from .care import TASK_INTENT, decide, record_decision
from .clock import Clock, to_iso
from .config import Settings
from .extractor import extract, is_chatter, is_question, merge
from .llm import LLMClient
from .interrupt import choose_presentation
from .approvals import ApprovalService
from core.router import route
from .memory import MemoryService
from .policy import Policy
from .privacy import ambiguous_source, channel_memory, cloud_ok, shareable_memory
from .scheduler import Scheduler
from .storage import Store
from .vault import Vault

try:  # M1 事件总线（开发源码下与已安装包都兼容）
    from core.events import EventBus
    from core.models.config import ModelConfig
    from core.models.gateway import ModelGateway, UsageLedger, make_http_transport
    from core.observability import Metrics
    from core.ingest import IngestService
    from core.plugins import GrantStore, PluginHost
    from core.tasks import TaskEngine, TaskStore, build_builtin_tools
except Exception:  # pragma: no cover - 极简安装只包含 src/abs_lab 时的回退
    EventBus = ModelConfig = ModelGateway = UsageLedger = Metrics = make_http_transport = None
    IngestService = GrantStore = PluginHost = TaskEngine = TaskStore = build_builtin_tools = None

try:
    from core.learning import LearningService
except Exception:  # pragma: no cover - M0-M4 installations
    LearningService = None


@dataclass
class Turn:
    reply: str
    proposed: list[dict] = field(default_factory=list)
    saved: list[dict] = field(default_factory=list)
    suggestions: list[dict] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)
    reminders: list[dict] = field(default_factory=list)
    card_text: str = ""

    @property
    def reply_plain(self) -> str:
        """The reply without the text rendering of candidate cards."""
        return self.reply.replace(self.card_text, "", 1) if self.card_text else self.reply


class Core:
    def __init__(self, settings: Settings | None = None, clock: Clock | None = None):
        self.settings = settings or Settings()
        self.settings.ensure_dirs()
        self.clock = clock or Clock(self.settings.tz)
        self.lock = threading.RLock()
        self.store = Store(self.settings.db_path)
        self.metrics = Metrics() if Metrics else None
        self.events = EventBus(self.store.conn) if EventBus else None
        # EventBus and Store intentionally share the Core connection.  Make
        # their transaction locks identical so worker threads cannot commit
        # a built-in tool while an event is being persisted.
        if self.events:
            self.events.lock = self.store.lock
        self.model_config = ModelConfig.from_env() if ModelConfig else None
        self.gateway = (ModelGateway(self.model_config, usage=UsageLedger(self.store.conn), audit=self._gateway_audit)
                        if ModelGateway else None)
        self.memory = MemoryService(self.store, Vault(self.settings.vault_dir, self.clock), self.clock, self.events)
        self.learning = LearningService(self.store, self.clock) if LearningService else None
        self.approvals = ApprovalService(self.store, self.clock, self.events, self.memory,
                                          on_resolved=self._approval_resolved)
        self.grants = GrantStore(self.store.conn, audit=self.store.audit) if GrantStore else None
        self.plugin_host = PluginHost(self.grants) if PluginHost else None
        self.ingest = IngestService(self) if IngestService else None
        # Agent workers run in a bounded thread pool.  Give the task store its
        # own WAL connection so a worker commit cannot interrupt the legacy
        # Core connection while a built-in tool is reading or writing it.
        self.task_store = TaskStore(self.settings.db_path) if TaskStore else None
        tools = build_builtin_tools(self) if build_builtin_tools else None
        self.tasks = TaskEngine(self.task_store, tools=tools, event_bus=self.events) if TaskEngine and self.task_store else None
        self.scheduler = Scheduler(self.store, self.clock,
                                   profile_time_getter=(self.learning.reminder_not_before if self.learning else None))
        self.approvals.scheduler = self.scheduler
        self.policy = Policy(self.store, self.clock, {
            "memory.delete": self._delete_handler,
            "calendar.export_ics": lambda p: capabilities.export_ics(self.store, self.clock, self.settings.export_dir),
            "message.draft": capabilities.draft_message,
            "data.export": lambda p: datatools.export_all(self),
            "data.delete_all": lambda p: datatools.delete_all(self),
        })
        s = self.settings
        self._legacy_fast_role = None
        if self.gateway and s.llm_enabled:
            # Keep the legacy ABS_LLM_* settings working while routing the
            # call through the M1 gateway. New role-based settings continue
            # to use the gateway's normal SecretStore transport.
            fast = self.model_config.role("fast")
            if not fast.base_url:
                self._legacy_fast_role = fast
                fast.base_url, fast.model = s.llm_base_url, s.llm_model
                legacy_transport = make_http_transport(s.llm_base_url, s.llm_api_key)
                gateway_transport = self.gateway._http_transport
                self.gateway.transport = lambda cfg, body: (
                    legacy_transport(cfg, body) if cfg.role == "fast" and cfg.base_url == s.llm_base_url
                    else gateway_transport(cfg, body)
                )
        self.llm = (LLMClient(s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_timeout,
                              on_call=self._llm_audit,
                              gateway=self.gateway if s.llm_enabled else None)
                    if s.llm_enabled else None)
        if self.learning:
            self.learning.attach_llm(self.llm)

    def _approval_resolved(self, approval: dict, decision: str, fields: dict) -> None:
        """Apply the side effect for a resolved plan, profile, or candidate approval."""
        kind = approval.get("kind")
        if self.learning and kind == "save":
            # Store only the decision and field names, never candidate text.
            self.learning.record("candidate_decision", {"decision": decision},
                                 subject_id=approval.get("payload_ref"), plugin_id="builtin.chat",
                                 ts=to_iso(self.clock.now()))
            if decision == "edit":
                self.learning.record("edit", {"fields": sorted(fields)},
                                     subject_id=approval.get("payload_ref"), plugin_id="builtin.chat",
                                     ts=to_iso(self.clock.now()))
            return
        if kind == "profile" and self.learning:
            self.learning.resolve_proposal(approval, decision, fields)
            return
        if not self.tasks or kind != "plan":
            return
        task_id = approval.get("payload_ref")
        if not task_id:
            return
        if decision == "approve":
            self.tasks.approve(task_id)
        elif decision == "reject":
            self.tasks.cancel(task_id)

    # Kept for embedders that used the M4 callback name.
    _task_approval_resolved = _approval_resolved

    def create_task(self, request: str, *, context_id: str = "ctx_unknown"):
        """Create a planned task and persist the single plan approval card."""
        if not self.tasks:
            raise RuntimeError("任务执行引擎不可用")
        task = self.tasks.create(request, context_id=context_id, require_approval=True)
        return self._with_plan_approval(task)

    def retry_task(self, task_id: str):
        return self._with_plan_approval(self.tasks.retry(task_id))

    def _with_plan_approval(self, task):
        if task.status == "awaiting_approval" and task.plan:
            # Keep the plan approval idempotent across retries.  The task
            # remains awaiting_approval until the user resolves this card.
            risk = task.plan.risk_ceiling if task.plan.risk_ceiling in {"low", "medium", "high"} else "medium"
            self.approvals.create(kind="plan", title="确认执行任务计划", detail=task.plan.summary,
                                  risk=risk, reason="任务执行前需要确认计划与风险范围",
                                  evidence_ids=[task.context_id] if task.context_id != "ctx_unknown" else [],
                                  reversible=True, payload_ref=task.id,
                                  idempotency_key=f"task-plan:{task.id}")
        return task

    handle_task_message = create_task

    def _llm_audit(self, op: str, outcome: str, ms: int) -> None:
        """每次调用模型记一条审计：操作、结果、耗时。不记内容。"""
        self.store.audit(to_iso(self.clock.now()), "llm.call", None, op=op, outcome=outcome, ms=ms)
        if self.metrics:
            self.metrics.count("model.calls")
            self.metrics.observe("model.call_ms", ms / 1000)
        # ModelGateway now records token usage and cost for every model call;
        # do not add a second zero-token compatibility row here.

    def _gateway_audit(self, row: dict) -> None:
        self.store.audit(to_iso(self.clock.now()), "gateway.call", None,
                         role=row.get("role"), outcome=row.get("outcome"), ms=row.get("ms"),
                         tokens=row.get("tokens", 0))
        if self.metrics:
            self.metrics.count("model.calls")
            self.metrics.observe("model.call_ms", float(row.get("ms", 0)) / 1000)

    def _sync_gateway_privacy(self) -> None:
        """Only the role synthesized from ABS_LLM_* inherits the chat switch."""
        if self._legacy_fast_role is not None and self.model_config.role("fast") is self._legacy_fast_role:
            self._legacy_fast_role.allow_sensitive = self.share_sensitive

    @property
    def share_sensitive_memories(self) -> bool:
        if not self.private or not self.share_sensitive:
            return False
        if self.gateway and self.settings.llm_enabled:
            return self.model_config.role("fast").allow_sensitive
        return True

    def candidates(self, text: str) -> list:
        """抽取候选：允许发给云端时先用模型，再用规则补上模型漏掉的；模型失败就只用规则。"""
        now = self.clock.now()
        candidates = extract(text, now)
        self._sync_gateway_privacy()
        if self.llm and not is_question(text) and cloud_ok(text, self.share_sensitive):
            got = self.llm.extract(text, now)
            if got is not None:
                sensitive = not cloud_ok(text, False) or any(c.sensitivity == "sensitive" for c in got + candidates)
                candidates = merge(got, candidates, sensitive_source=sensitive)
        if ambiguous_source(text, [c.content for c in candidates if c.sensitivity == "normal"],
                            [c.content for c in candidates if c.sensitivity == "sensitive"]):
            for c in candidates:
                c.sensitivity = "sensitive"
        return candidates

    proactivity = property(lambda self: self.store.get_setting("proactivity"))
    private = property(lambda self: self.store.get_setting("channel_private") == "true")
    share_sensitive = property(lambda self: self.store.get_setting("llm_share_sensitive") == "true")
    persona = property(lambda self: persona.load(self.store.get_setting("persona")))

    def say(self, key: str, **values: str) -> str:
        return persona.say(self.persona, key, **values)

    def _delete_handler(self, params: dict) -> dict:
        mem = self.memory.get(params.get("memory_id"))
        if not mem:
            raise ValueError("记忆不存在")
        return self.memory.delete(mem)

    def sync_vault(self) -> list[str]:
        with self.lock:
            return vaultsync.sync_from_files(self)

    def handle_message(self, text: str) -> Turn:
        with self.lock:
            text = (text or "").strip()
            self._sync_gateway_privacy()
            if text and self.learning:
                self.learning.record("active_time", {"hour": self.clock.local(self.clock.now()).hour, "active": 1},
                                     plugin_id="builtin.chat", ts=to_iso(self.clock.now()))
            notes = self.sync_vault()
            if not text:
                return Turn("\n".join(notes) or self.say("fallback"))
            reply = commands.dispatch(self, text)
            if reply is None:
                reply = pending.resolve(self, text)
            turn = Turn(reply) if reply is not None else self._process(text)
            if notes:
                turn.reply = "\n".join(notes + [turn.reply])
            turn.reminders = self.tick(sync=False)
            return turn

    def _candidate_approval(self, mem: dict, candidate, context_id: str, *,
                            origin: str = "chat", plugin_id: str | None = None) -> dict:
        """统一为主动和被动候选生成 Approval，并附上来源依据。"""
        risk = "high" if mem["sensitivity"] == "sensitive" or candidate.category in {"allergy", "diet"} else "medium"
        source = "passive" if origin == "passive" else "chat"
        effective = self.learning.effective_proactivity(self.proactivity) if self.learning else self.proactivity
        presentation = choose_presentation(proactivity=effective, risk=risk, category=candidate.category,
                                           source=source, used=0, evidence_ids=[context_id])
        reason = f"来自{'被动来源' if origin == 'passive' else '主动消息'}：{candidate.content[:120]}"
        approval = self.approvals.create(
            kind="save", title=mem["title"], detail=mem["content"], risk=risk, reason=reason,
            evidence_ids=[context_id], reversible=True, payload_ref=mem["id"], sensitivity=mem["sensitivity"],
            presentation=presentation.surface, idempotency_key=f"memory:{mem['id']}")
        out = dict(mem)
        out.update({"approval_id": approval["id"], "presentation": presentation.surface,
                    "reason": presentation.reason, "evidence_ids": [context_id],
                    "origin": origin, "plugin_id": plugin_id})
        return out

    def _process(self, text: str) -> Turn:
        # Questions must be answered from existing memory before extraction.
        # Some natural questions contain task-like words ("交什么费用",
        # "不能吃什么") and the extractor would otherwise turn the question
        # itself into a new candidate.
        if is_question(text):
            return answer.answer(self, text)
        intents = route(text, source_type="chat", trusted=True)
        cands = self.candidates(text)
        if not cands and is_chatter(text):  # 先判断闲聊：「在吗」不是提问
            return Turn(self.say("fallback"))
        cid = self.memory.log_context(text)
        turn, lines, cards = Turn(""), [], []
        for c in cands:
            mem = self.memory.add(c, cid, active=c.explicit)
            if self.events:
                self.events.publish("candidate.created", {"memory_id": mem["id"], "status": mem["status"]},
                                    sensitive=mem.get("sensitivity") == "sensitive", source_id=cid)
            if c.explicit:
                note = render.reminder_note(self.scheduler.plan(mem), self.clock)
                lines.append(self.say("saved", title=render.title(mem, self.private), handle=str(mem["handle"]), extra=note))
                turn.saved.append(channel_memory(self.memory.get(mem["id"]), self.private))
            else:
                mem = self._candidate_approval(mem, c, cid)
                intent = next((item for item in intents if item.text in c.content or c.content in item.text), None)
                if intent is not None:
                    mem["reason"] = intent.reason
                cards.append(render.card(mem, self.clock, self.private))
                turn.proposed.append(channel_memory(mem, self.private))
        if cards:
            # Text clients (CLI, future WeChat) need the cards as text; the app
            # draws them as interactive slips, so remember the block to strip.
            turn.card_text = "\n" + "\n".join(cards) + "\n" + render.card_hint(len(cards))
            lines.append(self.say("propose") + turn.card_text)
        care_lines, turn.suggestions = self._care(text, cid, {m["id"] for m in turn.saved + turn.proposed})
        if not cands and TASK_INTENT.search(text):
            lines.append(self._task_reply(text, care_lines))
        else:
            lines += [self.say("suggest_prefix") + line for line in care_lines]
        if not cands and not turn.suggestions:
            self.store.execute("DELETE FROM context_items WHERE id = ?", (cid,))  # 没用上的原话不保存
        turn.reply = "\n".join(lines) or self.say("fallback")
        return turn

    def _care(self, text: str, cid: str, exclude: set[str]) -> tuple[list[str], list[dict]]:
        effective = self.learning.effective_proactivity(self.proactivity) if self.learning else self.proactivity
        said, suppressed = decide(text, self.memory.list(), effective, self.private, exclude, self.clock.now())
        lines, out = [], []
        for s in said:
            did = record_decision(self.store, self.clock, "message", "suggest", [s.memory["id"]], s.reason, cid)
            lines.append(f"{s.reason}（#{s.memory['handle']}）。")
            out.append({"memory_id": s.memory["id"], "handle": s.memory["handle"], "reason": s.reason,
                        "kind": s.kind, "decision_id": did, "evidence_ids": [cid] if cid else []})
        for mem, why in suppressed:
            record_decision(self.store, self.clock, "message", "silent", [mem["id"]], why, cid)
        return lines, out

    def _task_reply(self, text: str, care_lines: list[str]) -> str:
        if not self.llm or not cloud_ok(text, self.share_sensitive):
            return (self.say("task_offline") + " ".join(care_lines)) if care_lines else self.say("fallback")
        allow_sensitive = self.share_sensitive_memories
        prefs = [m["content"] for m in self.memory.list() if m["kind"] in ("preference", "fact")
                 and m["category"] != "note" and shareable_memory(m, allow_sensitive)]
        learned_style = self.learning.style_prompt() if self.learning else ""
        reply = self.llm.chat(self.persona["style_prompt"] + learned_style + "简短回答，不编造事实。已知偏好：" + "；".join(prefs), text)
        tail = [self.say("suggest_prefix") + line for line in care_lines]  # 敏感约束在本地补上，不经过模型
        return "\n".join([reply or self.say("fallback")] + tail)

    def tick(self, sync: bool = True) -> list[dict]:
        """到点的提醒。Web 后台线程定时调用；CLI 每轮调用；每条消息处理完也会调用。"""
        with self.lock:
            out = [{"reminder_id": None, "memory_id": None, "handle": None, "text": n, "sensitive": False}
                   for n in (vaultsync.sync_from_files(self) if sync else [])]
            self.memory.expire_pending()
            for r in self.scheduler.tick(self.proactivity):
                mem = r["memory"]
                hidden = mem["sensitivity"] == "sensitive" and not self.private
                body = "有一条敏感提醒，请到私密通道查看" if hidden else r["reason"]
                self.memory.mirror(self.memory.get(mem["id"]))  # 重复的事排了下一次，文件跟着更新
                out.append({"reminder_id": r["id"], "memory_id": mem["id"], "handle": mem["handle"],
                            "sensitive": mem["sensitivity"] == "sensitive", "decision_id": r["decision_id"],
                            "body": body,  # without the persona prefix and the chat-command hint
                            "text": f"{self.say('fired_prefix')}{body}\n回复「完成 #{mem['handle']}」"
                                    f"「推迟 #{mem['handle']}」或「不用了 #{mem['handle']}」。"})
                if self.learning and r.get("kind") == "overdue":
                    self.learning.record("reminder_reaction", {"reaction": "no_response",
                                         "category": mem.get("category", "")},
                                         subject_id=mem["id"], plugin_id="builtin.chat", ts=to_iso(self.clock.now()))
                if self.events:
                    self.events.publish("reminder.fired", {"reminder_id": r["id"], "memory_id": mem["id"],
                                                            "handle": mem["handle"]},
                                        sensitive=mem["sensitivity"] == "sensitive", source_id=mem["id"])
            now = self.clock.now()
            if self.learning:
                self.learning.maintain(now=now, reflect=sync)
                self.learning.signals.prune(now=to_iso(now))
                # Proposal cards are quiet inbox items; they never activate a trait.
                self.learning.materialize_proposals(self.approvals, now=to_iso(now))
            if (self.learning.effective_proactivity(self.proactivity) if self.learning else self.proactivity) == "active" and (now.hour, now.minute) >= (8, 30) and \
                    self.store.get_setting("last_brief") != now.date().isoformat():
                self.store.set_setting("last_brief", now.date().isoformat())
                record_decision(self.store, self.clock, "brief", "remind", [], "积极模式的每日简报")
                out.append({"reminder_id": None, "memory_id": None, "handle": None, "sensitive": False,
                            "text": insights.brief_text(self)})
            return out
