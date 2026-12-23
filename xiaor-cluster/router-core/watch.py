#!/usr/bin/env python3
from datetime import datetime, timedelta
import xiaor_config as xc
from pathlib import Path
from decision_review import verify_choice
import casebook
import alwayson
import evolve_client
import json
import time
import re
import subprocess
import urllib.error
from router_core import (
    CFG,
    CORE,
    ROOT,
    STATE,
    db,
    lock,
    setting,
    save,
    workers,
    systems,
    record_event,
    dispatch,
    read_json,
)


from mobile import brief, clip, decision_text, remember_view


def collect(c):
    first = not setting(c, "initialized")
    for p in sorted((ROOT / "router/mailbox/inbox").glob("*.msg")):
        if setting(c, "mail:" + p.name):
            continue
        content = p.read_text(errors="replace").strip().split("\t", 2)
        if len(content) == 3 and content[0] in workers():
            n = record_event(c, "mail:" + p.name, content[0], content[2])
            if first:
                c.execute("update events set sent=1 where id=?", (n,))
        save(c, "mail:" + p.name, "1")
    for s in systems():
        key = "monitor:" + s["name"]
        save(c, "monitor-sample:"+s["name"], f"{s['name']} {s['status']} · Beszel 采样 {s['updated']}")
        prev = setting(c, key)
        if prev and prev != s["status"] and not setting(c, "mute:" + key):
            record_event(
                c,
                key + ":" + s["updated"],
                "router",
                f"Beszel 主机 {s['name']} 从 {prev} 变为 {s['status']}，采样更新 {s['updated']}。",
            )
        # Keep only the current unresolved incident for this exact host.
        prefix = key + ":"
        with c:
            c.execute("""update events set status='closed' where status='open'
                        and substr(source,1,length(?))=? and
                        (? or id < (select max(id) from events where substr(source,1,length(?))=?))""",
                      (prefix, prefix, s["status"] == "up" or bool(setting(c, "mute:" + key)), prefix, prefix))
        save(c, key, s["status"])
    save(c, "initialized", "1")


JOB_SUMMARY_LIMIT = 4500


def _seek_completion_tail(stream):
    # Include the whole record crossing the 64 KiB boundary, even for a long result.
    block = 65536
    start = max(0, stream.seek(0, 2) - block)
    while start:
        previous = max(0, start - block)
        stream.seek(previous)
        newline = stream.read(start - previous).rfind(b"\n")
        if newline >= 0:
            start = previous + newline + 1
            break
        start = previous
    stream.seek(start)


def completions(c):
    for r in c.execute("select * from jobs where reported=0").fetchall():
        d = ROOT / "jobs" / r["id"]
        end = d / "exit"
        if end.exists():
            outcome = "结束" if end.read_text().strip() == "0" else "失败"
        elif (d / "cancelled").exists():
            outcome = "已取消"
        elif d.exists() and time.time() - d.stat().st_mtime > 90:
            pid = (d / "pid").read_text().strip() if (d / "pid").exists() else ""
            if pid.isdigit() and Path("/proc", pid).exists():
                continue
            outcome = "已中断"
        else:
            continue
        ok = outcome == "结束"
        summary = ""
        log = d / "events.jsonl"
        if log.exists():
            with log.open("rb") as f:
                _seek_completion_tail(f)
                for l in f:
                    try:
                        item = json.loads(l)
                    except (UnicodeError, ValueError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    result = item.get("result")
                    if item.get("event") == "result" and isinstance(result, dict):
                        result = result.get("response")
                    elif item.get("type") != "result":
                        continue
                    if isinstance(result, str) and result.strip():
                        summary = result
        if len(summary) > JOB_SUMMARY_LIMIT:
            summary = summary[:JOB_SUMMARY_LIMIT] + f"\n【摘要已截断】完整记录见 {log.absolute()}"
        body = f"{r['worker']} 任务 {r['id']} {outcome}。\n" + summary
        # record_event caps the entire body at 2200 characters. Keep its worker
        # validation and source deduplication while storing the full job report.
        if r["worker"] not in workers() and r["worker"] != "router":
            raise ValueError("未知目标")
        c.execute(
            "insert or ignore into events(source,worker,body) values(?,?,?)",
            ("job:" + r["id"], r["worker"], body),
        )
        if r["origin"].startswith("event:") and ok:
            c.execute(
                "update events set status='closed' where id=?",
                (r["origin"].split(":")[1],),
            )
        c.execute("update jobs set reported=1 where id=?", (r["id"],))
        c.commit()


def quiet_hours():
    return xc.in_quiet_hours()


REMINDER_INTERVAL = 24 * 3600
MAX_REMINDERS = 2


def due_choices(c, now):
    if quiet_hours() or int(setting(c, "phone-reminder-retry-after","0")) > int(now.timestamp()):
        return []
    last_digest = int(setting(c, "phone-last-reminder-digest", "0"))
    if last_digest and int(now.timestamp()) < last_digest + REMINDER_INTERVAL:
        return []
    rows = c.execute("""select p.id,p.slot,b.data from phone_choices p join events e on e.id=p.event
        join phone_briefs b on b.event=p.event where e.sent=1 and e.status='open' and p.state='open'
        and not exists(select 1 from phone_followups f where f.choice=p.id and f.event=e.id and f.delivered=0)
        and coalesce((select until_at from case_receipts r where r.event=p.event and r.choice in (0,p.id)
        and action='later' order by r.id desc limit 1),0)<=?
        and (select count(*) from case_receipts r where r.event=p.event and r.choice=p.id
             and r.action='remind')<?
        and e.attempt>0 and coalesce((select delivered from phone_followups f
            where f.choice=p.id and f.event=p.event),e.attempt)<=?
        order by coalesce((select delivered from phone_followups f where f.choice=p.id and f.event=p.event),e.attempt),p.id""",(int(now.timestamp()),MAX_REMINDERS,int(now.timestamp())-REMINDER_INTERVAL))
    choices = []
    for r in rows:
        item = json.loads(r["data"])["items"][r["slot"]-1]
        facts = item["facts"]
        blocked = item.get("blocked_on_owner") is True or (
            any(w in facts for w in ("卡住","卡在","阻塞","停在","暂停"))
            and any(w in facts for w in ("等你","等用户","等待确认","待确认","等待批准")))
        choices.append((blocked,r["id"],item))
    return choices


def phone_digest(entries):
    lines, shown = [], []
    multiple = sum(len(ids) for _, _, ids in entries) > 1
    for _, data, ids in entries:
        notice = data["notice"].strip()
        if notice:
            line = clip(notice, 420)
            if line not in lines:
                lines.append(line)
        for item, choice in zip(data["items"], ids):
            shown.append(choice)
            lines.append(decision_text(item, len(shown) if multiple else None))
    return "\n\n".join(lines), shown


def select_batch(entries):
    batch = []
    for entry in entries:
        candidate = batch + [entry]
        if len(phone_digest(candidate)[0].encode()) > 1900:
            break
        batch = candidate
    message, shown = phone_digest(batch)
    return batch, message, shown


def deliver(c):
    # Worker reports go through inbox_review.py while this switch exists; host monitor
    # alerts (Beszel up/down) still go out here, otherwise nobody hears that a host dropped.
    monitor_only = (STATE / "pause-proactive-wechat").exists()
    if not setting(c, "wechat-ready") or quiet_hours():
        return
    rows = c.execute("""select * from events e where status='open' and attempt<? and (sent=0 or exists(
                        select 1 from phone_followups f join phone_choices p on p.id=f.choice and p.event=f.event
                        where f.event=e.id and f.delivered=0 and p.state='open'))
                        and (? = 0 or source like 'monitor:%')
                        order by id""", (int(time.time()) - 300, int(monitor_only))).fetchall()
    prepared = []
    brief_failed = False
    for r in rows:
        if quiet_hours():
            return not brief_failed
        if r["source"].startswith("job:") and r["body"].split("\n", 1)[0].endswith(" 结束。"):
            source = c.execute("""select e.source from jobs j join phone_choices p on j.origin='phone:'||p.id
                                  join events e on e.id=p.event where j.id=?""", (r["source"][4:],)).fetchone()
            if source and source[0].startswith("monitor:") and setting(c, "mute:" + ":".join(source[0].split(":", 2)[:2])):
                with c:
                    c.execute("update events set status='closed' where id=?", (r["id"],))
                continue
        if r["source"].startswith("mail:"):
            same = c.execute("""select 1 from events where worker=? and body=? and source like 'mail:%'
                                and id<? and ((sent=0 and status='open') or attempt>?) limit 1""",
                             (r["worker"], r["body"], r["id"], int(time.time())-86400)).fetchone()
            if same:
                with c:
                    c.execute("update events set status='closed' where id=?", (r["id"],))
                continue
        with c:
            c.execute("update events set attempt=? where id=?", (int(time.time()), r["id"]))
        try:
            data = brief(c, r)
        except Exception as e:
            brief_failed = True
            print("brief", r["id"], type(e).__name__, flush=True)
            continue
        if data.get("routine") is True and not data["items"] and not any(
                term in r["body"] for term in ("失败", "已中断", "已取消")):
            with c:
                c.execute("update events set status='closed' where id=?", (r["id"],))
            continue
        open_items = c.execute("select id,slot from phone_choices where event=? and state='open' order by slot",
                               (r["id"],)).fetchall()
        if r["sent"]:
            waiting = {rec[0] for rec in c.execute("select choice from phone_followups where event=? and delivered=0",(r["id"],))}
            open_items = [rec for rec in open_items if rec["id"] in waiting]
        visible = {**data, "notice": "" if r["sent"] else data["notice"], "items": [data["items"][i["slot"]-1] for i in open_items]}
        if visible["items"] or visible["notice"].strip():
            prepared.append((r["id"], visible, [i["id"] for i in open_items]))
        else:
            with c:
                c.execute("update events set status='closed' where id=?", (r["id"],))

    send_current(c, prepared)
    return not brief_failed


def send_current(c, prepared):
    current = []
    stamp = int(time.time())
    for event, data, ids in prepared:
        if not c.execute("select 1 from events where id=? and status='open'",(event,)).fetchone():
            continue
        def ready(choice):
            delay = c.execute("""select until_at from case_receipts where event=? and choice in (0,?)
                and action='later' order by id desc limit 1""",(event,choice)).fetchone()
            return not delay or delay[0]<=stamp
        if not ready(0):
            continue
        available = {row[0] for row in c.execute("select id from phone_choices where event=? and state='open'",(event,))}
        pairs = [(i,item) for i,item in zip(ids,data["items"]) if i in available and ready(i)]
        if pairs or (not ids and data["notice"]):
            current.append((event,{**data,"items":[item for _,item in pairs]},[i for i,_ in pairs]))
    entries = current
    now = datetime.now(xc.get_tz())
    reminders = [] if (STATE / "pause-proactive-wechat").exists() else due_choices(c, now)
    if reminders:
        # Give nearby four-hour deadlines one bounded window to join the same message.
        gather_until = int(setting(c, "phone-reminder-gather-until", "0"))
        if not gather_until and len(due_choices(c, now + timedelta(minutes=10))) > len(reminders):
            gather_until = int(now.timestamp()) + 600
            save(c, "phone-reminder-gather-until", str(gather_until))
        if int(now.timestamp()) < gather_until:
            reminders = []
    if reminders:
        followups = [(None, {"followup":True,"notice":"⏰ 还有待你决定的事","items":[item]}, [choice])
                     for _,choice,item in reminders]
        entries = entries + followups
    if not entries:
        return
    checked = []
    for event, data, ids in entries:
        notice = data["notice"]
        if not ids:
            checked.append((event,data,[]))
            continue
        for choice,item in zip(ids,data["items"]):
            card = verify_choice(c,choice,item)
            if card is not None:
                if event is not None and notice and len((notice+decision_text(card)).encode())>1800:
                    checked.append((event,{"notice":notice,"items":[]},[]))
                    notice=""
                checked.append((event,{**data,"notice":notice,"items":[card]},[choice]))
                notice = ""
        if event is not None and notice:
            checked.append((event,{**data,"notice":notice,"items":[]},[]))
        elif event is not None and not data.get("routine") and not any(entry[0]==event for entry in checked):
            monitor = c.execute("select body from events where id=? and sent=0 and source like 'monitor:%'",(event,)).fetchone()
            if monitor:
                checked.append((event,{"notice":monitor[0],"items":[]},[]))
    with lock("case-notify"):
        checked = [entry for entry in checked if
                   (entry[0] is None or c.execute("select 1 from events where id=? and status='open'",(entry[0],)).fetchone())
                   and all(c.execute("""select 1 from phone_choices p join events e on p.event=e.id
                       where p.id=? and p.state='open' and e.status='open'
                       and coalesce((select until_at from case_receipts where event=e.id and choice in (0,p.id)
                           and action='later' order by id desc limit 1),0)<=?""",(i,int(time.time()))).fetchone() for i in entry[2])]
        batch, message, shown = select_batch(checked)
        if batch:
            send_verified(c,batch,message,shown,now)


def send_verified(c, entries, message, shown, now):
    weclaw_dir = xc.resolve_path(None, "weclaw_dir", "~/.weclaw")
    owner = json.loads((weclaw_dir / "router-owner.json").read_text())
    if quiet_hours() or alwayson._wechat_window_blocked(c):
        return
    if any(event is None for event,_,_ in entries):
        save(c,"phone-reminder-retry-after",str(int(now.timestamp())+300))
    pre_mtime, pre_age = alwayson._wechat_context_token_info()
    try:
        result = read_json(xc.get_wechat_api(), {"Content-Type": "application/json"},
                           {"to": owner["User"], "text": message}, timeout=18)
    except urllib.error.HTTPError as err:
        detail = alwayson._read_http_error_detail(err)
        codes = re.findall(r"(?:errcode|code|ret)[^a-zA-Z0-9-]{1,8}(-?\d+)",detail,re.I)
        hints = [word for word in ("expired", "quota", "limit", "context_token", "too long", "rate",
                                  "过期", "条数", "频率", "限额", "长度") if word in detail.lower()]
        print("wechat delivery failed",err.code,"gateway codes",codes,"hints",hints,flush=True)
        if alwayson._is_wechat_window_error(err.code, detail, is_media=False, token_age_seconds=pre_age):
            alwayson._record_wechat_window_block(
                c, detail, expected_mtime=pre_mtime, touch_blocked_at=True
            )
            return
        raise
    if result.get("status") == "ok":
        alwayson._clear_wechat_window_block(c, ack_alert=True, expected_mtime=pre_mtime)
        with c:
            if any(event is None for event, _, _ in entries):
                c.execute("insert or replace into settings values('phone-last-reminder-digest',?)",
                          (str(int(now.timestamp())),))
                c.execute("delete from settings where k='phone-reminder-gather-until'")
            for event,data,ids in entries:
                if event is not None:
                    # Zero marks a sibling awaiting its first verified notification.
                    c.execute("""insert or ignore into phone_followups(choice,event,delivered)
                        select p.id,p.event,0 from phone_choices p join events e on e.id=p.event
                        where p.event=? and p.state='open' and e.sent=0""",(event,))
                for choice,card in zip(ids,data["items"]):
                    row=c.execute("""select p.event,p.slot,b.data from phone_choices p join phone_briefs b
                                     on b.event=p.event where p.id=?""",(choice,)).fetchone()
                    brief_data=json.loads(row["data"])
                    brief_data["items"][row["slot"]-1]=card
                    c.execute("update phone_briefs set data=? where event=?",
                              (json.dumps(brief_data,ensure_ascii=False),row["event"]))
            c.executemany("update events set sent=1 where id=?", [(e[0],) for e in entries if e[0] is not None])
            for event,data,ids in entries:
                if event is None:
                    for choice in ids:
                        owner_event = c.execute("select event from phone_choices where id=?",(choice,)).fetchone()
                        if owner_event:
                            casebook.receipt(c,owner_event[0],choice,"remind","router",str(int(now.timestamp())))
            if shown:
                delivered_at = int(time.time())
                c.executemany("""insert or replace into phone_followups(choice,event,delivered)
                              select id,event,? from phone_choices where id=?""",
                              [(delivered_at,choice) for choice in shown])
                remember_view(c, shown)
    else:
        raise RuntimeError("微信网关未确认送达")


INBOX_DEBOUNCE = 60


def _inbox_service():
    patrol = CFG.get("patrol") if isinstance(CFG, dict) else None
    checks = patrol.get("checks") if isinstance(patrol, dict) else None
    if not isinstance(checks, dict):
        checks = {}
    service = checks.get("inbox_service")
    if not isinstance(service, str) or not service.strip():
        services = checks.get("services")
        if not isinstance(services, (list, tuple)):
            services = ()
        service = next(
            (unit for unit in services if isinstance(unit, str) and "inbox" in unit),
            "xiaor-router-inbox",
        )
    return service.strip().removesuffix(".timer").removesuffix(".service") + ".service"


def wake_inbox(c):
    # Only the inbox delivery mode owns worker notifications under this switch.
    if not (STATE / "pause-proactive-wechat").exists():
        return
    import inbox_review

    inbox_review.initialize(c)
    inbox_review.collect(c)
    if quiet_hours() or not setting(c, "wechat-ready"):
        return
    now = int(time.time())
    # Anchor the window to the first queued receipt. A steady stream must not
    # postpone a batch forever. The regular inbox timer remains a fallback.
    if not c.execute(
        """select 1 from inbox_queue where batch is null and queued_at<=?
           union all select 1 from inbox_batch where state='ready' and tries<? limit 1""",
        (now - INBOX_DEBOUNCE, inbox_review.MAX_REVIEW_TRIES),
    ).fetchone():
        return
    last = int(setting(c, "inbox-last-wake", "0"))
    if 0 <= now - last < INBOX_DEBOUNCE:
        return
    # Use the same user unit as patrol. A child of the watch oneshot would
    # be killed on exit, and running model review inline would stall monitoring.
    subprocess.run(["systemctl", "--user", "--no-block", "start", "--", _inbox_service()],
                   check=True, timeout=5)
    save(c, "inbox-last-wake", str(now))


def run_watch(c):
    from session_history import sync_wechat

    failures = []
    for name, step, args in (
        ("sync_wechat", sync_wechat, (c,)),
        ("collect", collect, (c,)),
        ("fire_due_timers", alwayson.fire_due_timers, (c, record_event)),
        ("completions", completions, (c,)),
        ("run_handoffs", casebook.run_handoffs, (c, dispatch, record_event)),
        ("wake_inbox", wake_inbox, (c,)),
        ("deliver", deliver, (c,)),
        ("remind_wechat_window", alwayson.maybe_remind_wechat_window, (c,)),
    ):
        try:
            if step(*args) is False:
                failures.append(name)
        except Exception as e:
            failures.append(name)
            print(name, type(e).__name__, str(e)[:110], flush=True)
    if failures:
        print("watch skipped heartbeat:", ", ".join(failures), flush=True)
        return
    try:
        evolve_client.write_heartbeat(STATE, source="watch", release_dir=CORE)
    except Exception as e:
        print("heartbeat", type(e).__name__, str(e)[:110], flush=True)


if __name__ == "__main__":
    c = db()
    with lock("watch"):
        run_watch(c)
