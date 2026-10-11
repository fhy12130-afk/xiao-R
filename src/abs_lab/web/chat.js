// 对话区：消息、确认卡片和提醒下面的快捷按钮。
import { $, API_ORIGIN, api, btn, el } from "./api.js";

const listeners = [];
export const onChange = (fn) => listeners.push(fn);
const changed = () => listeners.forEach((fn) => fn());

export function say(who, text, cls, actions) {
  const li = el("li", { class: "msg " + cls }, el("span", { class: "who" }, who), el("pre", {}, text), actions || null);
  $("#log").append(li);
  li.scrollIntoView({ block: "end" });
}

// 点过的一行按钮全部禁用，避免重复提交
const once = (fn) => async (ev) => {
  ev.currentTarget.closest(".row").querySelectorAll("button").forEach((b) => (b.disabled = true));
  await fn();
};

export async function post(path, body, method = "POST") {
  try {
    const d = await api(path, { method, body: body ? JSON.stringify(body) : undefined });
    if (d && d.message) say("秘书", d.message, "bot");
    return d;
  } catch (e) { say("错误", e.message, "err"); } finally { changed(); }
}

function proposalRow(m) {
  return el("div", { class: "row", role: "group", "aria-label": `#${m.handle} ${m.title}` },
    el("span", { class: "note" }, `#${m.handle} ${m.title}`),
    btn("记下", once(() => m.approval_id ? post(`/approvals/${m.approval_id}`, { decision: "approve" }) : post(`/memories/${m.id}/confirm`)), "primary"),
    btn("不用", once(() => m.approval_id ? post(`/approvals/${m.approval_id}`, { decision: "reject" }) : post(`/memories/${m.id}/reject`))),
    btn(m.sensitivity === "sensitive" ? "标为一般" : "标为敏感", once(() =>
      post(`/memories/${m.id}`, { sensitivity: m.sensitivity === "sensitive" ? "normal" : "sensitive" }, "PATCH"))));
}

export function reminderRow(r) {
  return el("div", { class: "row" },
    btn("完成", once(() => post(`/memories/${r.memory_id}/feedback`, { action: "done" })), "primary"),
    btn("推迟 1 小时", once(() => post(`/memories/${r.memory_id}/feedback`, { action: "snooze", minutes: 60 }))),
    btn("不用了", once(() => post(`/memories/${r.memory_id}/feedback`, { action: "dismiss" }))));
}

export function showReminder(r) {
  say("提醒", r.text, "rem", r.memory_id ? reminderRow(r) : null);
}

export async function send(text) {
  say("你", text, "me");
  try {
    const res = await fetch(API_ORIGIN + "/api/v1/message/stream", {
      method: "POST", headers: { "Content-Type": "application/json", "X-ABS-Client": "web" },
      body: JSON.stringify({ text }),
    });
    if (!res.ok || !res.body) throw new Error("消息流连接失败");
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const part = await reader.read();
      buf += decoder.decode(part.value || new Uint8Array(), { stream: !part.done });
      const blocks = buf.split("\n\n"); buf = blocks.pop() || "";
      for (const block of blocks) {
        const line = block.split("\n").find((x) => x.startsWith("data: "));
        if (!line || line === "data: {}") continue;
        const envelope = JSON.parse(line.slice(6));
        if (!envelope.ok) throw new Error(envelope.error?.message || "消息处理失败");
        const d = envelope.data;
        const rows = d.proposed.length ? el("div", {}, d.proposed.map(proposalRow)) : null;
        say("秘书", d.reply, "bot", rows);
        d.reminders.forEach(showReminder);
      }
      if (part.done) break;
    }
  } catch (e) { say("错误", e.message, "err"); }
  changed();
}

$("#form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const text = $("#input").value.trim();
  if (text) { $("#input").value = ""; send(text); }
});
