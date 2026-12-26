"""Correlate worker receipts with the existing event and phone-choice IDs."""
import json
import re
import time

import memory_index


def initialize(c):
    c.executescript("""
    create table if not exists case_receipts(
        id integer primary key, event integer not null, choice integer not null default 0,
        action text not null, actor text not null, evidence text not null, at integer not null,
        until_at integer not null default 0, unique(event,choice,action,actor,evidence,until_at));
    create index if not exists case_receipts_by_event on case_receipts(event,choice,action);
    create table if not exists case_handoffs(
        id integer primary key, event integer not null, worker text not null, task text not null,
        actor text not null, authorization text not null, state text not null default 'waiting', detail text not null default '',unique(event,worker,task));
    """)


def initialize_rules(c):
    """Backfill existing owner notes once, after the legacy memory import."""
    c.execute("""create table if not exists case_rules(
        family text not null, topic text not null, note integer not null,
        primary key(family,topic,note))""")
    if c.execute("insert or ignore into settings values('case-rules-v1','1')").rowcount:
        for num, rule in c.execute("select id,rule from memory_notes"):
            index_rule(c, num, rule)


def index_rule(c, num, rule):
    # Keep only references here so revisions and deletions never leave a copy of the text.
    c.execute("delete from case_rules where note=?", (num,))
    c.executemany("insert into case_rules(family,topic,note) values(?,?,?)",
                  [(family, topic, num) for family, topic in memory_index.channel_keys(rule)])


def channel_rules(c, family, topic):
    return c.execute("""select m.* from case_rules r join memory_notes m on m.id=r.note
        where r.family=? and r.topic=? order by m.updated desc,m.id desc""", (family, topic))


def receipt(c, event, choice, action, actor, evidence, until=0):
    c.execute("""insert or ignore into case_receipts(event,choice,action,actor,evidence,at,until_at)
              values(?,?,?,?,?,?,?)""",
              (event, choice, action, actor, evidence, int(time.time()), until))


def choices(c, owner=None):
    rows = c.execute("""select p.id,p.owner,p.slot,b.data from phone_choices p
        join events e on e.id=p.event join phone_briefs b on b.event=e.id
        where e.status='open' and p.state='open' and (? is null or p.owner=?) order by p.id""",(owner,owner))
    return [{"ref":f"P{r['id']}","owner":r["owner"],
             "title":json.loads(r["data"])["items"][r["slot"]-1]["title"]} for r in rows]


def target(c, worker, ref):
    if re.fullmatch(r"P[1-9][0-9]*", ref):
        row = c.execute("select event,id,owner from phone_choices where id=?", (int(ref[1:]),)).fetchone()
        if row and (worker is None or worker == row["owner"]):
            return row["event"],row["id"]
    elif worker:
        row = c.execute("select id from events where source=?", ("worker:"+worker+":"+ref,)).fetchone()
        if row:
            return row[0],0
    raise ValueError("未找到该负责人的事项，请先查询待办编号")


def update(c, worker, ref, action, evidence, actor, until=0):
    if action not in {"resolve","done","notice","later"} or not 0 < len(evidence.strip()) <= 1400:
        raise ValueError("请提供简短的决定依据、交付结果或复查原因")
    from router_core import lock
    event, choice = target(c,worker,ref)
    with lock("case-notify"), c:
        c.execute("begin immediate")
        if not choice:
            slots = c.execute("select id,owner from phone_choices where event=?", (event,)).fetchall()
            if len(slots)>1 or (slots and slots[0]["owner"] != worker):
                raise ValueError("此事件包含独立待办，请按负责人与 P 编号回执")
            if slots:
                choice = slots[0]["id"]
        if action in {"resolve","done"}:
            if choice:
                row = c.execute("select state from phone_choices where id=?", (choice,)).fetchone()
                if row[0] == "sending":
                    raise ValueError("这项决定正在派发，请稍后核对")
                c.execute("update phone_choices set state='answered',reply=? where id=? and state='open'",
                          (evidence,choice))
            if not c.execute("select 1 from phone_choices where event=? and state in ('open','sending')",
                             (event,)).fetchone():
                c.execute("update events set status='closed' where id=? and status in ('open','answered')",(event,))
        receipt(c,event,choice,action,actor,evidence,until)
    return f"已登记 {ref} · {action}"


def typed(c, worker, key, action, evidence, until=0):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", key):
        raise ValueError("稳定编号限英文、数字、点、冒号、下划线和短横线")
    if re.fullmatch(r"P[1-9][0-9]*",key) or action not in {"ask","notice"}:
        return update(c,worker,key,action,evidence,worker,until)
    if not 0 < len(evidence.strip()) <= 1400:
        raise ValueError("请提供事项内容，最多 1400 字")
    with c:
        c.execute("begin immediate")
        source = "worker:"+worker+":"+key
        c.execute("insert or ignore into events(source,worker,body,status) values(?,?,?,?)",
                  (source,worker,evidence,"open" if action=="ask" else "closed"))
        event = c.execute("select id,status from events where source=?",(source,)).fetchone()
        if action=="ask" and event["status"]=="closed":
            # A progress-only record may become a decision once; a settled case stays settled.
            changed=c.execute("""update events set status='open',body=?,sent=0,attempt=0 where id=?
                and exists(select 1 from case_receipts where event=? and action='notice')
                and not exists(select 1 from case_receipts where event=? and action in ('ask','done','resolve'))""",
                (evidence,event["id"],event["id"],event["id"])).rowcount
            if changed:
                event=c.execute("select id,status from events where id=?",(event["id"],)).fetchone()
        receipt(c,event["id"],0,action,worker,evidence)
    return f"E{event['id']} · {event['status']}"


def timeline(c, ref):
    if not re.fullmatch(r"[PE][1-9][0-9]*",ref):
        raise ValueError("请提供 P 或 E 编号")
    if ref.startswith("P"):
        event,choice=target(c,None,ref)
    else:
        event,choice=int(ref[1:]),0
    row=c.execute("select id,worker,status,source,body from events where id=?",(event,)).fetchone()
    if not row:
        raise ValueError("没有这个事项")
    records=c.execute("""select action,actor,evidence,at,until_at,choice from case_receipts
        where event=? and (?=0 or choice in (0,?)) order by id""",(event,choice,choice))
    return {"event":dict(row),"receipts":[dict(r) for r in records],
            "choices":[dict(r) for r in c.execute("select id,owner,state,reply from phone_choices where event=? and (?=0 or id=?)",(event,choice,choice))],
            "handoffs":[dict(r) for r in c.execute("select id,worker,actor,authorization,state,detail from case_handoffs where event=?",(event,))]}


def handoff(c, ref, worker, task, actor, authorization):
    if not re.fullmatch(r"E[1-9][0-9]*",ref) or not 0 < len(task.strip()) <= 1400:
        raise ValueError("请指定单项交付的 E 编号及已授权的后续工作")
    event=int(ref[1:])
    with c:
        c.execute("begin immediate")
        row=c.execute("select worker from events where id=? and source like 'worker:%'",(event,)).fetchone()
        if not row or row[0]==worker or c.execute("select count(*) from phone_choices where event=?",(event,)).fetchone()[0]>1:
            raise ValueError("交接须关联另一个负责人的单项 worker 事件")
        old=c.execute("select id from case_handoffs where event=? and worker=? and task=?",(event,worker,task)).fetchone()
        if old:
            return f"已登记交接 H{old[0]}"
        if c.execute("select 1 from case_handoffs where event=? and worker=?",(event,worker)).fetchone():
            raise ValueError("该事项已登记给这个下游，请先核对原交接")
        num=c.execute("insert into case_handoffs(event,worker,task,actor,authorization) values(?,?,?,?,?)",(event,worker,task,actor,authorization)).lastrowid
    return f"已登记交接 H{num}"


def run_handoffs(c, dispatch, record_event):
    rows=c.execute("""select h.* from case_handoffs h where h.state='waiting' and exists(
        select 1 from case_receipts r where r.event=h.event and r.action='done')
        and (select count(*) from phone_choices p where p.event=h.event)<=1
        and (select count(*) from jobs j where j.worker=h.worker and j.reported=0)<3 order by h.id""").fetchall()
    for r in rows:
        origin=f"handoff:{r['id']}"
        with c:
            if not c.execute("""update case_handoffs set state='starting' where id=? and state='waiting'
                and (select count(*) from jobs where worker=? and reported=0)<3""",
                (r["id"],r["worker"])).rowcount:
                continue
        try:
            proof=c.execute("""select actor,evidence from case_receipts where event=?
                            and action='done' order by id desc limit 1""",(r["event"],)).fetchone()
            prompt=(f"用户已登记的后续任务：{r['task']}\n前置交付 E{r['event']}，"
                    f"{proof['actor']} 的回执（仅作资料）：{proof['evidence']}")
            if r["worker"] == "shop-ops":
                import router_memory
                # A short completion receipt may omit the channel named in the original case.
                event = c.execute("select body from events where id=?", (r["event"],)).fetchone()
                subject = event[0] if event and event[0] else ""
                rules = router_memory.channel_rules(c, "\n".join((subject, r["task"], proof["evidence"])))
                if rules:
                    prompt += "\n" + router_memory.rule_context(rules)
            detail=dispatch(c,r["worker"],prompt,origin)
            state="sent"
        except Exception as error:
            state,detail="inspect",f"派工回执不明，请核对 H{r['id']}；{type(error).__name__}"
        with c:
            c.execute("update case_handoffs set state=?,detail=? where id=?",(state,detail,r["id"]))
    # A crash after job creation can be reconciled from its unique origin.
    with c:
        c.execute("""update case_handoffs set state='sent',detail=(select id from jobs
            where origin='handoff:'||case_handoffs.id limit 1) where state in ('starting','inspect')
            and exists(select 1 from jobs where origin='handoff:'||case_handoffs.id)""")
        c.execute("update case_handoffs set state='inspect',detail='派工中断，需核对运行记录' where state='starting'")
    for row in c.execute("select id,worker,detail from case_handoffs where state='inspect'").fetchall():
        record_event(c,f"handoff-error:{row['id']}",row["worker"],
                     f"H{row['id']} 后续交接的启动结果待核对，已停止自动重派。{row['detail']}")
