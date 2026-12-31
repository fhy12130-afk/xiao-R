"""Correlate worker receipts with the existing event and phone-choice IDs."""
from datetime import datetime, timedelta
import json
import re
import time

import memory_daily
import memory_index


ROOT_CAUSE_REVIEW = (
    "日志报错或 OFFLINE、disconnected 状态即使反复出现也只说明现象。"
    "必须先读取产生该日志的执行脚本源码，核对触发日志的分支，再读取底层工具的原始状态字段，"
    "按故障时段交叉验证。只有证据支持该结论并排除其他合理解释后才能确认根因。"
    "例如无线续签断更时，核对脚本是只读 tunnelState 还是主动唤醒隧道，"
    "并对照设备原始元数据中的最近连接时间，不能从连续离线日志推断设备一直不在同一局域网。"
)


def initialize(c):
    c.executescript("""
    create table if not exists case_receipts(
        id integer primary key, event integer not null, choice integer not null default 0,
        action text not null, actor text not null, evidence text not null, at integer not null,
        until_at integer not null default 0, unique(event,choice,action,actor,evidence,until_at));
    create index if not exists case_receipts_by_event on case_receipts(event,choice,action);
    create index if not exists case_receipts_by_time on case_receipts(at);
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


_CHANNEL = re.compile(r"[#＃](\d{1,10})(?!\d)")
_SAMPLES = re.compile(r"(?<![\d./])(\d{1,5})\s*[/／]\s*(\d{1,5})(?![\d./])")
_MONTH_DAY = re.compile(r"(?:0[1-9]|1[0-2])[/／](?:0[1-9]|[12]\d|3[01])(?!\d)")
_COUNT_PREFIX = re.compile(r"采样(?:次数|数|结果)?\s*[:：=]?\s*(?:完成了?|成功)?\s*$")
_SAMPLE_FAILURE = r"采样\s*(?:不全|不完整|不足|未完成|失败|异常)"
_SAMPLE_RECOVERY = r"采样\s*(?:已恢复|正常|成功|完成|齐全)"
_COUNT_SUFFIX = re.compile(
    rf"(?:次\s*采样|少采样|采样\s*(?:$|[，,]|超时)|{_SAMPLE_FAILURE}|{_SAMPLE_RECOVERY}|"
    r"(?:次\s*)?(?:全部?|均|满\s*\d+\s*(?:s|秒))?\s*(?:无首字节?)?(?:超时|timed?\s*out))", re.I
)
_TIMEOUT = re.compile(r"超时|timed?\s*out", re.I)
_INCOMPLETE = re.compile(rf"少采样|{_SAMPLE_FAILURE}|未采满|漏采")
_RECOVERED = re.compile(rf"{_SAMPLE_RECOVERY}|已恢复正常")
_MATCH_SAMPLED = re.compile(r"\bmatch\s*(?:→|->)\s*[^\n()（）]{1,80}[(（]\s*[1-9]\d*\s*次采样", re.I)
_GROUP_ACCOUNT_META = re.compile(
    r"分组「([^」\n]{1,80})」(?:\s*[(（][^()（）\n]{0,80}[)）])?\s*[/／]\s*"
    r"(?:账号|渠道)「([^」\n]{1,80})」\s*[(（]\s*[#＃](\d{1,10})(?!\d)"
)
_ACCOUNT_ONLY_META = re.compile(
    r"(?:账号|渠道)「([^」\n]{1,80})」\s*[(（]\s*[#＃](\d{1,10})(?!\d)"
    r"(?:[^()（）\n]*?分组「([^」\n]{1,80})」)?"
)
_GROUP_ONLY_META = re.compile(r"分组「([^」\n]{1,80})」\s*[(（]\s*[#＃](\d{1,10})(?!\d)")
_ROUND_TIME = re.compile(r"^\s*(?:[\w.-]+：\s*)?[【\[]?([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
_CLOCK_SKEW = timedelta(minutes=5)
_WORKER_COPY_MINUTES = 15


def _sample_count(detail):
    # Prefer an explicitly labelled measurement over a date or another metric.
    candidate = None
    for match in _SAMPLES.finditer(detail):
        if _COUNT_PREFIX.search(detail[:match.start()]):
            return match
        suffix = detail[match.end():].lstrip()
        # A bare MM/DD before a status is a date. Explicit counts such as
        # "采样 12/25" and "12/25 次采样" still carry measurement evidence.
        if _MONTH_DAY.fullmatch(match[0]) and not suffix.startswith("次"):
            continue
        if _COUNT_SUFFIX.match(suffix):
            candidate = match
    return candidate


def _line_channel_meta(line, channels):
    """Extract account/group names only for channels that produced a sampling result on this line."""
    meta = {}
    if not channels:
        return meta
    for group, account, cid in _GROUP_ACCOUNT_META.findall(line):
        if cid in channels:
            meta[cid] = (account.strip(), group.strip())
    for account, cid, group in _ACCOUNT_ONLY_META.findall(line):
        if cid in channels and cid not in meta:
            meta[cid] = (account.strip(), (group or "").strip())
    for group, cid in _GROUP_ONLY_META.findall(line):
        if cid in channels and cid not in meta:
            meta[cid] = ("", group.strip())
    return meta


def _sampling_results_and_meta(report):
    """Return (results_by_channel, meta_by_channel). Empty result means verified recovery."""
    # A copied notification includes the model's own summary after the trail.
    # Neither part is a new observation, even if it spans several sentences.
    if re.search(r"连续\s*\d+\s*轮采样异常", report):
        return {}, {}
    results = {}
    meta = {}
    for line in re.split(r"[。\n；;]", report):
        # A parent (e.g. #10) and a sampled group (#32) can share a line.
        fields = _CHANNEL.split(line)
        line_channels = set()
        for channel, detail in zip(fields[1::2], fields[2::2]):
            detail = re.sub(r"(?:没有|未发生|无|未|零|(?<!\d)0\s*次)\s*超时|超时\s*[:：=]?\s*0\s*次", "", detail)
            timeout = _TIMEOUT.search(detail)
            counts = _sample_count(detail)
            sampled = re.search(r"采样|首字|漏采|未采满", detail)
            matched_sampled = _MATCH_SAMPLED.search(detail)
            # Keep direct status reports, but a generic channel label cannot
            # turn a date, quota or account ratio into a measurement.
            status = detail.strip(" )）:：")
            date = _MONTH_DAY.match(status)
            if date:
                status = status[date.end():].lstrip(" :：")
            direct_timeout = _TIMEOUT.match(status) and (date or re.search(r"巡检|分组|渠道|ccmax", line, re.I))
            if not (sampled or counts or status == "已恢复正常" or direct_timeout or matched_sampled):
                continue
            ratio = ""
            short = False
            if counts:
                done, total = map(int, counts.groups())
                if not total or done > total:
                    continue
                ratio = f"{done}/{total}"
                short = done < total
            if timeout:
                results[channel] = ratio + "超时"
                line_channels.add(channel)
            elif short or _INCOMPLETE.search(detail):
                results[channel] = ratio + ("采样失败" if "失败" in detail else "少采样")
                line_channels.add(channel)
            elif ratio or _RECOVERED.search(detail) or matched_sampled:
                results[channel] = ""
                line_channels.add(channel)
        if line_channels:
            meta.update(_line_channel_meta(line, line_channels))
    return results, meta


def sampling_results(report):
    """One result per channel per report. Empty result means a verified recovery."""
    results, _ = _sampling_results_and_meta(report)
    return results


def _format_channel_label(channel, meta):
    account, group = meta if meta else ("", "")
    if account and group:
        return f"渠道「{account}」(#{channel}，分组「{group}」)"
    if account:
        return f"渠道「{account}」(#{channel})"
    if group:
        return f"分组「{group}」(#{channel})"
    return f"渠道 #{channel}"


def _sampling_reports(c, since, now):
    """Use the worker's receipt clock, or the queue clock for unversioned reports."""
    if c is None:
        return
    tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    if not {"events", "case_receipts"} <= tables:
        return
    for event, version, stamp, worker, body, mirror in c.execute("""
            select e.id,r.id,r.at,e.worker,r.evidence,
                e.source like 'worker:%' and r.evidence=e.body and
                r.id=(select min(id) from case_receipts where event=e.id)
            from case_receipts r join events e on e.id=r.event
            where r.at between ? and ? and r.actor=e.worker order by r.at,r.id""", (since, now)):
        yield (event, 0 if mirror else version), stamp, worker, body
    if "inbox_queue" in tables:
        # Even an expired first receipt must not reappear under a later queue time.
        for event, stamp, worker, body in c.execute("""
                select e.id,q.queued_at,e.worker,e.body from inbox_queue q join events e on e.id=q.event
                where q.version=0 and q.queued_at between ? and ?
                and (e.source like 'worker:%' or e.source like 'job:%' or e.source like 'mail:%')
                and not (e.source like 'worker:%' and exists (
                    select 1 from case_receipts r where r.id=(select min(id) from case_receipts where event=e.id)
                    and r.actor=e.worker and r.evidence=e.body))
                order by q.queued_at,q.rowid""", (since, now)):
            yield (event, 0), stamp, worker, body or ""


def sampling_incidents(c, now, tz, *, current=None):
    """Map each channel's latest failing round to its rolling 24h alert."""
    since = now - 86400
    rounds = {}
    channel_meta = {}
    receipt_minutes = {}

    def record(stamp, body, key=None):
        # Queue collection can catch up on several explicitly timed rounds at once.
        if match := _ROUND_TIME.match(body):
            # Infer the day allowing a slightly fast sender, even across midnight.
            # Anchor future readings to receipt time so later scans keep the same key.
            latest = datetime.fromtimestamp(stamp, tz) + _CLOCK_SKEW
            measured = latest.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
            if measured > latest:
                measured -= timedelta(days=1)
            stamp = min(stamp, measured.timestamp())
            if not since <= stamp <= now:
                return
        results, meta = _sampling_results_and_meta(body)
        for channel, result in results.items():
            # Daily notes have minute precision. Mirrors and retries aren't new rounds.
            minute = int(stamp // 60)
            observations = rounds.setdefault(channel, {})
            if minute not in observations or (key is not None and stamp >= observations[minute][0]):
                observations[minute] = (stamp, result, key)
            info = meta.get(channel)
            if info:
                prev = channel_meta.get(channel)
                if prev is None or stamp >= prev[0] or (not prev[1][0] and info[0]):
                    channel_meta[channel] = (stamp, info)

    for key, stamp, worker, body in _sampling_reports(c, since, now):
        if not key[1] and _CHANNEL.search(body):
            summary = memory_daily.worker_summary(worker, body)
            receipt_minutes.setdefault(summary, []).append(int(stamp // 60))
        record(stamp, current.get(key, body) if current else body, key)
    for stamp, tag, body in memory_daily.recent_patrol_notes(now, tz):
        if tag == "worker" and any(0 <= stamp // 60 - minute <= _WORKER_COPY_MINUTES
                                   for minute in receipt_minutes.get(body, ())):
            continue  # A delayed copy must be close to a matching receipt.
        record(stamp, body)

    incidents = {}
    for channel, observations in rounds.items():
        ordered = sorted(observations.values(), reverse=True)
        if current is not None and ordered[0][2] not in current:
            continue
        chain = []
        for stamp, result, _ in ordered:
            if not result:
                break
            chain.append((datetime.fromtimestamp(stamp, tz), result))
        if len(chain) < 2:
            continue
        today = chain[-1][0].date() == datetime.fromtimestamp(now, tz).date()
        period, fmt = ("当日", "%H:%M") if today else ("近24小时", "%m-%d %H:%M")
        trail = " → ".join(f"{at.strftime(fmt)} {result}" for at, result in reversed(chain))
        key = f"sampling:{channel}:{max(observations)}"
        label = _format_channel_label(channel, channel_meta.get(channel, (0, ("", "")))[1])
        incidents[key] = f"{label} {period}已连续 {len(chain)} 轮采样异常，建议排查上游或暂缓调度。{trail}。"
    return incidents


def sampling_alerts(c, now, tz, *, current=None):
    """Inbox reviews only surface their own latest round."""
    return list(sampling_incidents(c, now, tz, current=current).values())


_SAMPLING_PREFIX = re.compile(
    r"^(?:(?:渠道|分组)(?:「[^」\n]+」\(#\d+(?:，分组「[^」\n]+」)?\)| #\d+) "
    r"(?:当日|近24小时)已连续 \d+ 轮采样异常，建议排查上游或暂缓调度。[^\n]*(?:\n|$))+"
)


def with_sampling_alerts(text, alerts):
    """Keep independent results, including when a reviewer downplays a repeated failure."""
    if alerts is None:
        return text
    # An earlier outbox draft may be overtaken by a recovery before delivery.
    text = _SAMPLING_PREFIX.sub("", text or "")
    if not alerts:
        return text
    affected = set()
    for alert in alerts:
        text = text.replace(alert, "")
        affected.update(_CHANNEL.findall(alert))
    parts = re.split(r"(?<=[。！？!?；;\n])", text)
    kept = []
    in_scope = True
    for part in parts:
        channels = set(_CHANNEL.findall(part))
        if channels:
            in_scope = bool(channels & affected)
        elif "采样" in part:
            in_scope = True
        if in_scope and re.search(r"偶尔波动|偶发波动|先不用管|只是小提醒", part):
            continue
        kept.append(part)
    return "\n".join([*alerts, "".join(kept).strip()]).strip()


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
