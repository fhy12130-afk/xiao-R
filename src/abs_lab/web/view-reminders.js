// 提醒：等你处理的、已经过期的、接下来要提醒的（按天分组）。
import { get } from "./api.js";
import { reminderActions } from "./chat-items.js";
import { CATEGORY, RECURRENCE, concealed, dayKey, dayLabel, isOverdue, timeLabel, titleOf, when } from "./format.js";
import { loadMemories, on, prefill, state } from "./store.js";
import { empty, h, pageHead, tag } from "./ui.js";

const KIND = { due: "到期", followup: "跟进", snooze: "推迟后", overdue: "过期" };

export async function mount(root) {
  const sub = h("span", { class: "sub" });
  const body = h("div", { class: "page-body" });
  root.append(pageHead("提醒", sub), body);

  async function render() {
    const [r, brief] = await Promise.all([get("/reminders"), get("/brief"), loadMemories()]);
    sub.textContent = brief.summary || "";
    const out = [];
    if (r.awaiting_reaction.length) out.push(section("等你处理", r.awaiting_reaction.map(awaitingRow)));
    const fired = new Set(r.awaiting_reaction.map((x) => x.memory_id));
    const overdue = [...state.memories.values()].filter((m) => isOverdue(m) && !fired.has(m.id));
    if (overdue.length) out.push(section("已经过期", overdue.map(overdueRow)));
    const days = new Map();
    for (const x of r.upcoming) {
      const key = dayKey(x.fire_at);
      if (!days.has(key)) days.set(key, { label: dayLabel(x.fire_at), rows: [] });
      days.get(key).rows.push(x);
    }
    for (const day of days.values()) out.push(section(day.label, day.rows.map(upcomingRow)));
    body.replaceChildren(out.length ? h("div", { class: "agenda" }, out)
      : empty("没有安排好的提醒", "说一件有时间的事，确认后就会出现在这里。", ["每周三下午3点组会", "提醒我明天上午10点交作业"], prefill));
  }

  await render();
  return { unmount: on("data", render) };
}

const section = (title, rows) => h("section", {}, h("h2", { text: title }), rows);

function awaitingRow(x) {
  const m = state.memories.get(x.memory_id);
  return h("div", { class: "slip reminder" },
    h("div", { class: "slip-top" }, h("span", { text: `${when(x.fired_at || x.fire_at)} 提醒过` }),
      m ? h("span", { text: CATEGORY[m.category] || "" }) : null),
    h("a", { class: "slip-title", href: `#/memories/${x.memory_id}`, text: m ? titleOf(m) : "一条提醒" }),
    m && !concealed(m) ? h("p", { class: "slip-why", text: x.reason }) : null,
    h("div", { class: "slip-foot" }, reminderActions(x.memory_id)));
}

function upcomingRow(x) {
  const m = state.memories.get(x.memory_id);
  return h("div", { class: "agenda-row" },
    h("span", { class: "agenda-time", text: timeLabel(x.fire_at) }),
    h("div", { class: "agenda-main" }, h("a", { href: `#/memories/${x.memory_id}`, text: m ? titleOf(m) : "一条提醒" }),
      m && !concealed(m) ? h("span", { class: "note", text: x.reason }) : null),
    h("span", { class: "row-actions" }, tag(KIND[x.kind] || x.kind), m?.recurrence ? tag(RECURRENCE[m.recurrence]) : null));
}

function overdueRow(m) {
  return h("div", { class: "agenda-row" },
    h("span", { class: "agenda-time", text: dayLabel(m.due_at) }),
    h("div", { class: "agenda-main" }, h("a", { href: `#/memories/${m.id}`, text: titleOf(m) }),
      m.counterpart && !concealed(m) ? h("span", { class: "note", text: `涉及 ${m.counterpart}` }) : null),
    h("span", { class: "row-actions" }, tag("过期", "high")));
}
