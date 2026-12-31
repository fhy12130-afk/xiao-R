"""Owner preferences, confirmed facts and concrete decisions."""
import json
import re
import sqlite3
import os
import tempfile
from pathlib import Path
from string import ascii_uppercase
import time
from datetime import datetime

import casebook
import memory_index
import person_store
import xiaor_config as xc


# decision_review.resolve_option reads group 1 as the selected letter.
OPTION_REPLY = re.compile(r"\s*(?:(?:选择?|执行)[ \t]*)?([A-Za-z])(?:吧)?[。！!]?\s*")
_NUMBER_REPLY = re.compile(r"\s*([1-9]|1\d|2[0-6])[ \t]*(?:处理一下|处理|执行|办理)吧?[。！!]?\s*")
_ALL_REPLY = re.compile(r"\s*(?:都|全部)(?:执行|处理)吧?[。！!]?\s*")
_NUMBER_LABEL = re.compile(
    r"(?m)(?:^|(?<=[；;。]))([ \t]*(?:[-*•][ \t]+)?(?:方案[ \t]*)?[（(]?)([1-9]\d?)(?=[：:、.．)）](?!\d))"
)


def is_option_reply(text):
    return bool(OPTION_REPLY.fullmatch(text) or _NUMBER_REPLY.fullmatch(text) or _ALL_REPLY.fullmatch(text))


def initialize(c):
    c.execute("""create table if not exists memory_notes(
        id integer primary key autoincrement, rule text unique not null, source text not null,
        session text not null, quote text not null, created integer not null, updated integer not null)""")
    c.execute("""create table if not exists confirmed_facts(
        id integer primary key, subject text not null, quote text not null,
        source text not null, recorded text not null, unique(source,subject,quote))""")
    # A given assistant turn can be answered only once, including on retries.
    c.execute("""create unique index if not exists confirmed_option_turn on confirmed_facts(source)
                 where source glob '选项确认/*'""")
    with c:
        if c.execute("insert or ignore into settings values('memory-import-v1','1')").rowcount:
            c.execute("""insert or ignore into memory_notes(rule,source,session,quote,created,updated)
                select text,'旧版记忆','','',coalesce(created,0),coalesce(created,0) from memory""")
        casebook.initialize_rules(c)


def stamp(ts):
    return datetime.fromtimestamp(ts, xc.get_tz()).date().isoformat() if ts else ""


def write(c, rule, source, session, quote, num=None, previous=None):
    rule = rule.strip()
    if not 1 <= len(rule) <= 600:
        raise ValueError("每条记忆限 1 至 600 字")
    now = int(time.time())
    with c:
        if num is None:
            c.execute("""insert into memory_notes(rule,source,session,quote,created,updated)
                         values(?,?,?,?,?,?) on conflict(rule) do nothing""",
                      (rule, source, session, quote, now, now))
            num = c.execute("select id from memory_notes where rule=?", (rule,)).fetchone()[0]
        else:
            try:
                changed = c.execute("""update memory_notes set rule=?,source=?,session=?,quote=?,updated=?
                        where id=? and rule=?""", (rule, source, session, quote, now, num, previous)).rowcount
            except sqlite3.IntegrityError:
                return "已有一条相同规则，原记录仍保留。"
            if not changed:
                return "这条记忆已发生变化，请重新查看。"
        casebook.index_rule(c, num, rule)
    return f"已记住 M{num} · {rule}"


def remove(c, num, previous):
    with c:
        changed = c.execute("delete from memory_notes where id=? and rule=?", (num, previous)).rowcount
        if changed:
            casebook.index_rule(c, num, "")
    return f"已忘记 M{num}。" if changed else "这条记忆已发生变化，请重新查看。"


def terms(text):
    keys = set(re.findall(r"[a-z0-9][a-z0-9_-]*", text.lower()))
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        keys.update(run[i:i+2] for i in range(max(1, len(run)-1)))
    return keys


def ranked(items, query, limit, recent=False):
    wanted = terms(query)
    def score(item):
        text = item["text"].lower()
        exact = bool(query.strip() and query.strip().lower() in text)
        return (exact, len(wanted & terms(text)))
    matches = sorted(items, key=score, reverse=True)
    return [m for m in matches if not query or recent or any(score(m))][:limit]


def _note(r):
    return {"id": f"M{r['id']}", "date": stamp(r["updated"]), "source": r["source"],
            "session": r["session"], "text": r["rule"], "quote": r["quote"]}


def _kiro_passthrough(rule):
    """An upstream billing rule can stand alone, independent of the cache note."""
    text = re.sub(r"\s+", "", rule).lower()
    match = re.search(r"上游(?:返回|返还)?的?(?:tokens?(?:计费)?透传|计费透传|透传计费)", text)
    return bool(memory_index.KIRO.search(rule) and match
                and not re.search(r"(?:不|未|禁止|取消|停止)(?:再)?(?:采用|按|使用)?$", text[:match.start()]))


def _billing_priority(rule):
    # Keep both parts of a split owner decision ahead of incidental billing mentions.
    passthrough = _kiro_passthrough(rule)
    cache = bool(re.search(r"缓存注入[^。；]{0,30}(?:正常|不(?:构成|算|代表|属于|是)(?:卖价|价格|成本)?倒挂)",
                           re.sub(r"\s+", "", rule)))
    return passthrough, cache


def channel_rules(c, text):
    """Recall explicit owner rules independently of FTS freshness and vector scores."""
    hits = []
    for family, topic in memory_index.channel_keys(text):
        # General billing notes must not crowd the explicit exception out of the prompt.
        rows = casebook.channel_rules(c, family, topic)
        for row in sorted(rows, key=lambda r: _billing_priority(r["rule"]), reverse=True):
            if person_store.is_vetoed(xc.xiaor_home(), row["rule"]):
                continue
            hits.append(_note(row))
            if len(hits) == 3:
                return hits
    return hits


def kiro_passthrough(rules):
    return any(_kiro_passthrough(r["text"]) for r in rules)


def rule_context(rules):
    lines = [f"{r['id']} · {r['date']} · {memory_index.redact(r['text'])}" for r in rules]
    if kiro_passthrough(rules):
        lines.append("审计、派工与汇报均须按此口径核对 Kiro。不得仅凭缓存注入后的倍率折算判定倒挂或建议提价。")
    return "渠道计费口径（仅适用于对应渠道，不构成操作授权）\n" + "\n".join(lines)


def preferences(c, query="", limit=12, recent=False):
    notes = (_note(r) for r in c.execute("select * from memory_notes order by updated desc,id desc"))
    return ranked(notes, query, limit, recent)


_RESULTS_ONLY = (
    "\n【后台开发汇报硬性约束】不汇报后台开发过程，只在测试、上线后统一汇报最终结果。"
    "微信和后台任务结项只简述业务结果、影响范围、是否需要用户操作和可回滚保障。"
    "失败、阻塞、需要决定时如实简报，不得臆测测试通过、已上线或可回滚。"
    "分支名、commit 哈希、编译环境、单测条数、.bak 备份路径和容器内网 IP "
    "只放工作区笔记 notes/，不得出现在对外汇报中。普通问答照常。"
)


def development_report_prompt(c, home):
    """Explicit memory rules outrank the profile, independent of recall and its limits."""
    for (rule,) in c.execute("select rule from memory_notes where rule like '%开发%' "
                             "or rule like '%后台%' or rule like '%上线%' order by updated desc,id desc"):
        style = person_store.development_report_style(rule)
        if style and not person_store.is_vetoed(home, rule):
            return _RESULTS_ONLY if style == "results_only" else ""
    return _RESULTS_ONLY if person_store.read_development_report_style(home) == "results_only" else ""


def record_fact(c, subject, quote, source, recorded=None):
    subject, quote = subject.strip(), quote.strip()
    if not subject or not quote or len(subject)>160 or len(quote)>600:
        raise ValueError("事实需要明确主题和简短的用户原话")
    if source.startswith("选项确认/"):
        raise ValueError("选项确认需要上一轮待选方案的完整原文")
    if is_option_reply(quote):
        # Direct tool calls do not pass through ask's WeChat log resolver.
        # Bind only to the last turn in this conversation, never an older menu.
        channel, _, sid = source.partition("/")
        if channel in {"wechat", "mac", "workbench", "terminal"} and sid and not sid.startswith("self-"):
            row = c.execute("select id,role,text from turns where sid=? order by id desc limit 1", (sid,)).fetchone()
            if row:
                history = [{"role": row[1], "content": row[2]}]
                if sid == "wechat-owner":
                    from session_history import supplement_wechat_notices

                    supplement_wechat_notices(c, history, wechat_log=False, received_ts=None)
                fact = record_option_confirmation(c, history, quote, source, row[0])
                if fact:
                    return fact
        raise ValueError("单独的选项回复需要上一轮待选方案的完整原文")
    return _store_fact(c, subject, quote, source, recorded)


def _resolve_confirmation(history, user_reply, turn_id):
    from decision_review import resolve_option

    if OPTION_REPLY.fullmatch(user_reply):
        return resolve_option(history, user_reply, turn_id)
    number = _NUMBER_REPLY.fullmatch(user_reply)
    if not history or not (number or _ALL_REPLY.fullmatch(user_reply)):
        return None
    offer = history[-1].get("content")
    if not isinstance(offer, str):
        return None
    # Normalize only explicit, contiguous numbered labels for the existing
    # resolver. Preserve its closed/proactive/ambiguous-menu checks and store
    # the original wording (including any restrictions), never model text.
    labels = list(_NUMBER_LABEL.finditer(offer))
    if number and not labels:
        return None  # A displayed numeric reference never selects a letter.
    if labels:
        if not 2 <= len(labels) <= 26 or any(int(m[2]) != i for i, m in enumerate(labels, 1)):
            return None
        normalized = _NUMBER_LABEL.sub(lambda m: m[1] + ascii_uppercase[int(m[2]) - 1], offer)
        history = [dict(history[-1], content=normalized)]
    letter = ascii_uppercase[int(number[1]) - 1] if number else "A"
    evidence = resolve_option(history, letter, turn_id)
    if evidence:
        evidence["user_reply"] = user_reply
        if not number:
            evidence["resolved_option_quote"] = offer
        else:
            evidence["resolved_option_quote"] = evidence["resolved_option_quote"].replace(letter, number[1], 1)
    return evidence


def record_option_confirmation(c, history, user_reply, source, turn_id):
    """Only the resolver can supply option evidence, never model tool arguments."""
    evidence = _resolve_confirmation(history, user_reply, turn_id)
    if not evidence:
        return None
    option = evidence["resolved_option_quote"]
    subject = ("选项确认 · " + option.splitlines()[0])[:160]
    # Full assistant quotes may exceed the limit for a user-supplied fact.
    quote = json.dumps(evidence, ensure_ascii=False)
    return _store_fact(c, subject, quote, f"选项确认/{source}/{turn_id}", evidence=evidence)


def _store_fact(c, subject, quote, source, recorded=None, *, evidence=None):
    recorded = recorded or datetime.now(xc.get_tz()).isoformat(timespec="seconds")
    with c:
        c.execute("insert or ignore into confirmed_facts(subject,quote,source,recorded) values(?,?,?,?)",
                  (subject,quote,source,recorded))
        row = c.execute("select * from confirmed_facts where source=? and subject=? and quote=?",
                        (source,subject,quote)).fetchone()
    if row is None:  # The menu was already answered with a different reply.
        return None
    dbfile = c.execute("pragma database_list").fetchone()[2]
    if dbfile:
        directory = Path(dbfile).parent / "confirmed-facts"
        directory.mkdir(exist_ok=True)
        detail = (f"用户原话：{evidence['user_reply']}\n\n所选方案原文：{evidence['resolved_option_quote']}"
                  if evidence else f"用户原话：{quote}")
        body = f"{row['recorded'][:10]} {subject}\n\n{detail}\n\n来源：{source}（{row['recorded']}）\n"
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=directory,delete=False) as tmp:
            tmp.write(body)
        os.replace(tmp.name,directory / f"F{row['id']}.md")
    return f"F{row['id']}"


def facts(c, query):
    records = ({"id":f"F{r['id']}", "text":r["subject"] + " · " + r["quote"],
                "date":r["recorded"], "source":r["source"]}
               for r in c.execute("""select * from confirmed_facts where source not glob '选项确认/*'
                                     order by recorded desc,id desc"""))
    return ranked(records, query, 5)


def decisions(c, query):
    records = []
    for r in c.execute("select * from confirmed_facts where source glob '选项确认/*' order by id desc"):
        evidence = json.loads(r["quote"])
        records.append({"id": f"F{r['id']}", "worker": "", "state": "answered",
                        "text": evidence["resolved_option_quote"], "reply": evidence["user_reply"],
                        "turn_id": evidence["turn_id"], "source": r["source"], "date": r["recorded"]})
    for r in c.execute("""select p.id,p.owner,p.slot,p.reply,p.state,e.attempt,b.data,
            (select actor from case_receipts r where r.event=p.event and r.choice=p.id
             and r.evidence=p.reply and r.action in ('resolve','done') order by r.id limit 1) as actor
            from phone_choices p
            join phone_briefs b on b.event=p.event join events e on e.id=p.event
            where p.reply is not null and p.state in ('sending','answered') order by p.id desc"""):
        item = json.loads(r["data"])["items"][r["slot"]-1]
        records.append({"id": f"P{r['id']}", "worker": r["owner"], "notification_date": stamp(r["attempt"]),
                        "state": r["state"], "text": f"{r['owner']} · {item['title']} · {item['question']}",
                        "reply": r["reply"], "source": r["actor"] or "历史微信答复"})
    for r in c.execute("select * from events where reply is not null order by id desc"):
        records.append({"id": f"E{r['id']}", "worker": r["worker"], "state": r["status"],
                        "text": f"{r['worker']} · {r['body'][:600]}", "reply": r["reply"]})
    # Include the actual answer in matching as well as the original question.
    for item in records:
        item["text"] += " → " + item["reply"][:600]
    return ranked(records, query, 5)


def lookup(c, query):
    rules = channel_rules(c, query)
    notes = (rules + [n for n in preferences(c, query, 5) if n not in rules])[:5]
    past = decisions(c, query)
    for n in notes:
        n["quote"] = n["quote"][:220]
    for d in past:
        d["text"] = d["text"].split(" → ", 1)[0][:360]
        d["reply"] = d["reply"][:240]
    return {"preferences": notes, "past_decisions": past, "confirmed_facts": facts(c,query)}


def command(c, cmd, args, origin, sid):
    if cmd == "/remember":
        return write(c, args, origin, sid, args) if args else "用法：/remember 长期规则"
    if cmd == "/memories":
        notes = preferences(c, args, 30)
        return "\n".join(f"{n['id']} · {n['date']} · {n['text']}" for n in notes) or "没有匹配的长期记忆。"
    token, _, rule = args.partition(" ")
    match = re.fullmatch(r"[Mm]?([1-9][0-9]{0,12})", token)
    if not match or (cmd == "/forget" and rule) or (cmd == "/revise" and not rule.strip()):
        return "用法：/forget M编号 或 /revise M编号 新规则"
    num = int(match[1])
    row = c.execute("select rule from memory_notes where id=?", (num,)).fetchone()
    if not row:
        return "没有这条记忆。"
    if cmd == "/forget":
        return remove(c, num, row[0])
    return write(c, rule, origin, sid, rule, num, row[0])
