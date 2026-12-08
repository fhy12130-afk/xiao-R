"""Owner preferences and read-only recall of concrete decisions."""
import json
import re
import sqlite3
import os
import tempfile
from pathlib import Path
import time
from datetime import datetime
from zoneinfo import ZoneInfo


def initialize(c):
    c.execute("""create table if not exists memory_notes(
        id integer primary key autoincrement, rule text unique not null, source text not null,
        session text not null, quote text not null, created integer not null, updated integer not null)""")
    c.execute("""create table if not exists confirmed_facts(
        id integer primary key, subject text not null, quote text not null,
        source text not null, recorded text not null, unique(source,subject,quote))""")
    with c:
        if c.execute("insert or ignore into settings values('memory-import-v1','1')").rowcount:
            c.execute("""insert or ignore into memory_notes(rule,source,session,quote,created,updated)
                select text,'旧版记忆','','',coalesce(created,0),coalesce(created,0) from memory""")


def stamp(ts):
    return datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai")).date().isoformat() if ts else ""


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
    return f"已记住 M{num} · {rule}"


def remove(c, num, previous):
    with c:
        changed = c.execute("delete from memory_notes where id=? and rule=?", (num, previous)).rowcount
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


def preferences(c, query="", limit=12, recent=False):
    notes = ({"id": f"M{r['id']}", "date": stamp(r["updated"]), "source": r["source"],
              "session": r["session"], "text": r["rule"], "quote": r["quote"]}
             for r in c.execute("select * from memory_notes order by updated desc,id desc"))
    return ranked(notes, query, limit, recent)


def record_fact(c, subject, quote, source, recorded=None):
    subject, quote = subject.strip(), quote.strip()
    if not subject or not quote or len(subject)>160 or len(quote)>600:
        raise ValueError("事实需要明确主题和简短的用户原话")
    recorded = recorded or datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    with c:
        c.execute("insert or ignore into confirmed_facts(subject,quote,source,recorded) values(?,?,?,?)",
                  (subject,quote,source,recorded))
        row = c.execute("select * from confirmed_facts where source=? and subject=? and quote=?",
                        (source,subject,quote)).fetchone()
    dbfile = c.execute("pragma database_list").fetchone()[2]
    if dbfile:
        directory = Path(dbfile).parent / "confirmed-facts"
        directory.mkdir(exist_ok=True)
        body = f"{row['recorded'][:10]} {subject}\n\n用户原话：{quote}\n\n来源：{source}（{row['recorded']}）\n"
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=directory,delete=False) as tmp:
            tmp.write(body)
        os.replace(tmp.name,directory / f"F{row['id']}.md")
    return f"F{row['id']}"


def facts(c, query):
    records = ({"id":f"F{r['id']}", "text":r["subject"] + " · " + r["quote"],
                "date":r["recorded"], "source":r["source"]}
               for r in c.execute("select * from confirmed_facts order by recorded desc,id desc"))
    return ranked(records, query, 5)


def decisions(c, query):
    records = []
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
    notes = preferences(c, query, 5)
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
