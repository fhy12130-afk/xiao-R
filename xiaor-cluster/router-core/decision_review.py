"""Check decision evidence from conversational offers and WeChat cards."""
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone, timedelta

import mobile
import router_core as core
from alwayson import (
    SPACED_MENU, _review_details, compact_menu_count, decision_recap, decision_topic, has_pending_review,
    label_options,
)

REVIEW = """你是小r，在微信发出前替用户核实这一个问题。原通知和旧卡只用于定位。
读现场资料，逐项检查：同一对象和这次事件现在还存在吗？是否已经答过、被后来安排取代或在授权内？有什么具体取舍只有用户能做？
材料里只写“待定”、过时的时间表、没有完成记录、反复转述同一旧消息，均不足以证明现在还在等。
读看板时比较记录时间。主机掉线本身不能证明作业受影响。可由负责人先做的核查不发给用户。
短期状态（费用、掉线、机器空闲等）须有近期直接证据，旧快照不算。长期未决定事项也要看有无后续记录。分工或旧提议单独不能证明用户必须决定。
发件人的汇总与引用它的旧卡是同一来源。优先引用负责方的直接记录。尤其是不可逆的进一步操作：用户已经完成原先要求时，只有独立证据表明有新问题需要用户选择才能再推。仅凭关机、失联、可能收费、建议释放等记录均不能证明有实际费用或需要释放。
已拍板后只有独立证据证实新风险使其中一项必须改判，才可对该项二次确认。此时 send 必须另附
{"original_decision":"用户原决定及范围","completed_items":["已办妥子项"],"remaining_item":"仅剩的子项","new_risk":"新查明的具体风险"}。
这些字段均须有现场依据，quote 要直接证明新风险。程序会先回溯再展示风险，其他字段只谈剩余子项的改判选项。证据不全返回 hold。首次提问省略这四个字段。
除此以外，如果资料显示这件事已经有了结果（用户答过、负责方已按某个选项执行或重投、被后来的安排取代、对象已不存在），返回 {"verdict":"resolved","source":"现场资料中的键","quote":"直接说明事项已解决的连续原文","reason":"哪条记录、什么时间说明已解决"}，这项会被关闭、不再提醒。
判断时以最新时间的记录为准：较早的“等用户定”被较晚的执行记录覆盖。
如果不能核实，返回 {"verdict":"hold","reason":"具体缺的证据或相反记录"}。
确实需要决定，返回 {"verdict":"send","source":"现场资料中的键","quote":"该来源里直接支持判断的连续原文",
"context":"给第一次听说此事的人解释对象、它有什么用、这次发生了什么以及哪份记录说明现状",
"stakes":"现在为何需要他判断，选不同做法或暂缓有什么具体后果",
"advice":"你建议怎样选，为什么","question":"用白话问一个能直接回答的问题"}。
一个字段一两句，整张卡控制在400个汉字。当前选项统一写作 A：…、B：…，多议题时程序会为每个字母加唯一议题前缀。各字段在微信里分段显示并自动带标签，字段里不要写“建议”“请你定”之类的前缀，也不要用 Markdown 符号。保留原事项和原负责人，别创造新任务、数值或时限。
引用这些选项时写“选 A”或“选 B”，技术缩写、路径和文件名保持原样。
不把技术细节当背景堆砌，必要的文件名、分支名和缩写当场解释。资料能定位主机时写明是哪一台，说明确切的执行前提，避免笼统说“本机”。"""


# Only 方案 permits a space instead of punctuation after the letter. Keep
# inline lists like "对比 A、B 两组" inside the original option's quote.
_LABEL = (
    r"(?![A-Za-z]、[ \t]*[A-Za-z](?![A-Za-z0-9]))"
    r"(?P<label>(?:\*\*)?(?P<scheme>方案[ \t]*)?[（(]?(?P<letter>[A-Za-z])(?:\*\*)?"
    r"(?(scheme)(?:[：:、.．)）]|[ \t]+)|[：:、.．)）])(?:\*\*)?)[ \t]*"
)
_LINE_START = r"^[ \t]*(?:[-*•][ \t]+)?"
_OPTION = re.compile(_LINE_START + _LABEL, re.MULTILINE)
# Space alone is too weak a separator for initials such as "B. Jones".
_INLINE_OPTION = re.compile(
    rf"(?:{_LINE_START}|(?<=[；;。])[ \t]*"
    rf"|(?<=[ \t])(?=(?:\*\*)?方案|[A-Z](?:[：:、．)）]|\.(?![ \t]*[A-Za-z])))){_LABEL}",
    re.MULTILINE,
)
_FOOTER = re.compile(r"(?m)^[ \t]*(?:老大|你|请)?(?:回个字母|回复[ ：:A-Za-z]|选哪|选一个|点头|拍板|我建议)")
# A status in the introduction can concern an earlier task ("已确定前提",
# "上次已选 A"). Require a standalone status or an explicit menu reference.
_STATUS = r"已(?:关闭|取消|结束|失效|确定|拍板)"
_CLOSED = re.compile(
    rf"(?:本轮|选项|选择|菜单|此事|该事项){_STATUS}"
    rf"|^[ \t]*{_STATUS}(?=$|[\s，。！？：:、A-Za-z]|方案|选项|菜单)"
    r"|(?:^[ \t]*|本轮|用户|老大|你|您|[（(：:，。；])已选(?:择)?[ \t]*[A-Za-z]|无需再选",
    re.MULTILINE,
)


def resolve_option(history, user_reply, turn_id):
    """Bind a short answer to one unambiguous, immediately preceding offer."""
    match = core.memory.OPTION_REPLY.fullmatch(user_reply)
    if not match or not history or not turn_id:
        return None
    last = history[-1]
    if (last.get("role") != "assistant" or last.get("_proactive") or last.get("closed")
            or last.get("state", "open") != "open"):
        return None
    offer = last.get("content")
    # Compact or space-only menus cannot supply an exact quote, and can make a separate
    # punctuated menu in the same offer ambiguous.
    if (not isinstance(offer, str) or _CLOSED.search(offer)
            or SPACED_MENU.search(offer) or compact_menu_count(offer)):
        return None
    labels = list(_OPTION.finditer(offer))
    if len(labels) < 2:
        # Inline separators are meaningful only within a single line of choices.
        # In a multiline menu, "节点 C: 日志" belongs to the surrounding option.
        labels = list(_INLINE_OPTION.finditer(offer))
        if labels and "\n" in offer[labels[0].start():labels[-1].start()]:
            return None
    letters = "".join(label["letter"].upper() for label in labels)
    choice = match[1].upper()
    if len(labels) < 2 or letters != "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:len(labels)] or choice not in letters:
        return None
    options = {}
    for i, label in enumerate(labels):
        if i + 1 < len(labels):
            end = labels[i + 1].start()
        else:
            footer = _FOOTER.search(offer, label.end())
            end = footer.start() if footer else len(offer)
        if not offer[label.end():end].strip():
            return None
        options[letters[i]] = offer[label.start("label"):end].strip()
    return {"user_reply": user_reply, "resolved_option_quote": options[choice], "turn_id": turn_id}


def sources(c, row, item):
    query = item["title"] + " " + item["question"]
    terms = core.memory.terms(query) - {row["owner"], "worker"}
    docs = {}
    for name in dict.fromkeys([row["owner"], "SUMMARY"]):
        if not re.fullmatch(r"[\w-]+", name):
            continue
        path = core.BOARD / (name + ".md")
        if path.is_file():
            lines = path.read_text(errors="replace").splitlines()
            scored = [(sum(len(t) for t in terms if t in line.lower()),i,line)
                      for i,line in enumerate(lines)]
            matching = [r for r in scored if r[0]]
            selected = sorted(matching,reverse=True)[:4] + matching[-4:]
            docs[name + "看板"] = "\n".join(line[:900] for _,_,line in sorted(set(selected),key=lambda r:r[1]))
            # Plan/hypothesis ids (S55, H13, P62 ...) tie later execution records to this card even
            # when those records share no wording with the question.
            ids = set(re.findall(r"(?<![A-Za-z0-9])[A-Z]{1,2}\d{1,3}(?![0-9])", item["title"]+item["question"]+item["facts"]))
            if ids:
                latest = [line for line in lines if any(re.search(r"(?<![A-Za-z0-9])"+i+r"(?![0-9])", line) for i in ids)][-4:]
                if latest:
                    docs[name + "看板中提到 " + "/".join(sorted(ids)) + " 的最新记录"] = "\n".join(line[:900] for line in latest)
    repo = core.ROOT / "workers" / row["owner"] / "tree"
    if row["owner"] in core.workers() and repo.is_dir() and "分支" in query:
        for branch in re.findall(r"(?<![\w/-])[a-zA-Z0-9][a-zA-Z0-9._/-]*-[a-zA-Z0-9._/-]+",query,re.ASCII)[:5]:
            probe = subprocess.run(["git","-C",str(repo),"show-ref","--verify","--quiet","refs/heads/"+branch],
                                   timeout=4,check=False,capture_output=True)
            if probe.returncode in (0,1):
                docs["本地分支 "+branch] = branch + (" 当前存在" if probe.returncode==0 else " 当前不存在")
    for record in c.execute("""select actor,evidence,action,at from case_receipts
            where event=? and choice in (0,?) order by id desc limit 6""",(row["event"],row["id"])):
        docs.setdefault("事项回执", "")
        docs["事项回执"] += f"{record['at']} {record['actor']} {record['action']} {record['evidence']}\n"
    for name, records in [("用户已确认事实",core.memory.facts(c,query)),
                          ("历史决定",core.memory.decisions(c,query)[:4])]:
        if records:
            docs[name] = json.dumps(records,ensure_ascii=False)
    if row["source"].startswith("monitor:"):
        host = row["source"].split(":",2)[1]
        sample = core.setting(c,"monitor-sample:"+host)
        if sample:
            docs["主机最近采样"] = sample
    rules = mobile.delegation_rules({"worker":row["owner"]})
    if rules:
        docs["已有分工"] = rules
    return {key:value for key,value in docs.items() if value}


def close_resolved(c, row, reason):
    """Stop reminding about a choice whose outcome is already on record."""
    with c:
        changed = c.execute("""update phone_choices set state='answered',reply=? where id=? and event=? and state='open'
                            and exists(select 1 from events where id=phone_choices.event and status='open')""",
                            ("自动结案：" + reason, row["id"], row["event"])).rowcount
        if not changed:
            return
        core.casebook.receipt(c, row["event"], row["id"], "resolve", "核查", reason)
        if not c.execute("select 1 from phone_choices where event=? and state in ('open','sending')",
                         (row["event"],)).fetchone():
            c.execute("update events set status='answered' where id=? and status='open'", (row["event"],))
    print("decision auto-resolved", row["id"], reason[:120], flush=True)


def _review_card(item, result, prefix=""):
    # An old card can flag a reconfirmation, but only fresh evidence can justify it.
    recap = decision_recap(result)
    if not recap and _review_details(item, result):
        raise ValueError("二次确认缺少原决定、已办子项、剩余子项或新风险")
    card = dict(item, facts=result["context"], stakes=result["stakes"],
                advice=result["advice"], question=result["question"])
    fields = ("title", "facts", "stakes", "advice", "question")
    for key in fields:
        value = card[key].strip()
        if not value:
            return None
        card[key] = label_options(value, prefix)
    card["facts"] = recap + card["facts"]
    if len("".join(card[k] for k in fields).encode()) < 1650:
        return card
    return None


def verify_choice(c, choice, item):
    row = c.execute("""select p.id,p.event,p.owner,e.worker as sender,e.source,e.body,
        exists(select 1 from phone_choices q join events other on other.id=q.event
               where q.id<>p.id and q.state='open' and other.status='open') as multiple
        from phone_choices p join events e
        on e.id=p.event where p.id=? and p.state='open' and e.status='open'""",(choice,)).fetchone()
    if not row:
        return None
    try:
        docs = sources(c,row,item)
    except (OSError,subprocess.SubprocessError) as error:
        print("decision evidence unavailable",choice,type(error).__name__,flush=True)
        docs = {}
    payload = {"原通知":row["body"],"旧卡":item,"现场资料":docs}
    # Cards are checked separately, then batched across events. The choice id
    # disambiguates identical titles even when the batch order changes.
    multiple = row["multiple"] or has_pending_review()
    prefix = f"{decision_topic(item['title'])}·P{choice}" if multiple else ""
    signature = hashlib.sha256((REVIEW+prefix+json.dumps(payload,ensure_ascii=False,sort_keys=True)).encode()).hexdigest()
    previous = c.execute("select * from decision_reviews where choice=? and event=?",(choice,row["event"])).fetchone()
    now = int(time.time())
    if previous and now < previous["retry"] and signature == previous["signature"]:
        return json.loads(previous["card"])
    card = None
    reason = "没有能交叉核实的现场资料"
    retry = 1800
    if docs:
        try:
            payload["核查时间"] = datetime.fromtimestamp(now,timezone(timedelta(hours=8))).isoformat(timespec="minutes")
            result = mobile.structured(REVIEW,payload)
            reason = str(result.get("reason") or "缺少可验证的原文或说明")[:500]
            source = result.get("source")
            quote = (result.get("quote") or "").strip()
            summary_only = row["sender"] == "overseer" and source in {"SUMMARY看板", "overseer看板"}
            verified = not summary_only and source in docs and len(quote) >= 5 and quote in docs[source]
            if result.get("verdict") == "resolved" and verified and (result.get("reason") or "").strip():
                close_resolved(c, row, f"{reason}（{source} · {quote}）")
                return None
            if result.get("verdict") == "send" and verified:
                card = _review_card(item, result, prefix)
                if card:
                    reason = result["source"]+" · "+quote
                    retry = 300
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            reason = "核实暂未完成 · "+type(error).__name__
            retry = 300
    with c:
        c.execute("insert or replace into decision_reviews values(?,?,?,?,?,?,?)",
                  (choice,row["event"],signature,now,now+retry,json.dumps(card,ensure_ascii=False),reason))
    return card
