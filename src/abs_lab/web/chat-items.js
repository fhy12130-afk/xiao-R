// 对话记录里的条目：你说的话、秘书的回复、待确认的便签、提醒。
import { patch, post } from "./api.js";
import { refsRow, taskSlip } from "./chat-cards.js";
import { CATEGORY, RECURRENCE, concealed, titleOf, when } from "./format.js";
import { changed, state } from "./store.js";
import { btn, busy, facts, field, h, put, seal, tag } from "./ui.js";

export const entry = (cls, who, ...body) =>
  h("article", { class: `entry ${cls}` }, h("span", { class: "sr-only", text: who + "：" }), ...body);
const text = (t) => h("p", { class: "entry-text", text: t });

export const userEntry = (t) => entry("me", "你", text(t));
export const noteEntry = (t) => entry("note", "秘书", text(t));
export const errorEntry = (t, retry) => entry("error", "秘书", text(t), retry ? h("div", { class: "row-actions" }, btn("重试", retry)) : null);

// 一轮回复：文字 + 每个候选一张便签 + 明确保存的盖章 + 依据。
export function turnEntry(data) {
  if (data.task) return entry("bot", "秘书", text(data.reply), taskSlip(data.task, data.approval));
  const body = [text(data.reply_plain || data.reply)];
  for (const m of data.proposed || []) body.push(proposalSlip(m));
  for (const m of data.saved || []) body.push(savedSlip(m));
  body.push(refsRow("依据", (data.sources || []).map((s) => s.memory_id)));
  body.push(refsRow("相关记忆", (data.suggestions || []).map((s) => s.memory_id)));
  return entry("bot", "秘书", ...body);
}

export function factsOf(m) {
  if (concealed(m)) return null;
  const time = m.due_at ? when(m.due_at, m.due_has_time) + (m.recurrence ? `，${RECURRENCE[m.recurrence]}` : "") : "";
  return facts([["时间", time], ["涉及", m.counterpart || ""]], true);
}

function slipTop(m) {
  return h("div", { class: "slip-top" }, h("span", { text: CATEGORY[m.category] || m.category }),
    m.sensitivity === "sensitive" ? tag("敏感", "high") : null);
}

// 待确认的便签。点「记下」才保存，盖章表示这条记忆经过你确认。
function proposalSlip(m) {
  const slip = h("section", { class: "slip", "aria-label": `待确认：${titleOf(m)}` });
  const render = () => {
    const actions = h("div", { class: "row-actions" },
      btn("记下", busy(approve), { kind: "primary" }), btn("修改", () => edit()), btn("忽略", busy(reject)),
      btn(m.sensitivity === "sensitive" ? "标为一般" : "标为敏感", busy(toggleSensitive), { kind: "quiet" }));
    put(slip, slipTop(m), h("p", { class: "slip-title", text: titleOf(m) }), factsOf(m),
      m.sensitivity === "sensitive" ? h("p", { class: "slip-why", text: "敏感内容不会写进 Markdown 文件，也不会发给云端模型。" }) : null,
      h("div", { class: "slip-foot" }, actions, h("span", { class: "seal-slot", "aria-hidden": "true" })));
  };
  async function approve() {
    const res = await post(`/approvals/${m.approval_id}`, { decision: "approve" });
    settle(res.approval.status, res.message);
    changed();
  }
  async function reject() {
    if (m.approval_id) await post(`/approvals/${m.approval_id}`, { decision: "reject" });
    else await post(`/memories/${m.id}/reject`);
    settle("rejected");
    changed();
  }
  async function toggleSensitive() {
    const res = await patch(`/memories/${m.id}`, { sensitivity: m.sensitivity === "sensitive" ? "normal" : "sensitive" });
    Object.assign(m, res.memory);
    render();
  }
  function settle(status, message = "") {
    if (!slip.querySelector(".slip-foot")) render();  // 从「修改」表单保存时，先换回便签
    if (status === "rejected") {
      slip.classList.add("dimmed");
      slip.querySelector(".slip-foot").replaceChildren(h("span", { class: "slip-result", text: "已忽略" }));
      return;
    }
    const note = (message.match(/会在[^。]*提醒你。/) || [""])[0];
    slip.classList.add("done");
    slip.querySelector(".slip-foot").replaceChildren(
      h("div", { class: "sealed-text" }, h("strong", { text: `已记下 #${m.handle}` }),
        note ? h("span", { class: "note", text: note }) : null,
        h("a", { href: `#/memories/${m.id}`, text: "查看" })),
      seal({ stamp: true }));
  }
  function edit() {
    const title = h("input", { class: "input", value: m.title, maxlength: "40" });
    const due = m.kind === "commitment" ? h("input", { class: "input", placeholder: "例如：周六下午3点（不改就留空）" }) : null;
    const error = h("p", { class: "field-error", role: "alert" });
    const form = h("form", { class: "slip-edit", onsubmit: busy(async (event) => {
      event.preventDefault();
      const body = {};
      if (title.value.trim() && title.value.trim() !== m.title) body.title = title.value.trim();
      if (due && due.value.trim()) body.due = due.value.trim();
      if (Object.keys(body).length) {
        const res = await patch(`/memories/${m.id}`, body);
        if (/没听懂/.test(res.message || "")) { error.textContent = res.message; return; }
        Object.assign(m, res.memory);
      }
      await approve();
    }) }, field("标题", title), due ? field("新的时间", due) : null, error,
    h("div", { class: "row-actions" }, btn("保存并记下", null, { kind: "primary", type: "submit" }), btn("取消", render)));
    slip.replaceChildren(slipTop(m), form);
    title.focus();
  }
  render();
  return slip;
}

// 明确说了「记住」「提醒我…」：直接保存，便签上已经盖好章。
function savedSlip(m) {
  return h("section", { class: "slip done", "aria-label": `已记下：${titleOf(m)}` }, slipTop(m),
    h("p", { class: "slip-title", text: titleOf(m) }), factsOf(m),
    h("div", { class: "slip-foot" }, h("div", { class: "sealed-text" }, h("strong", { text: `已记下 #${m.handle}` }),
      h("a", { href: `#/memories/${m.id}`, text: "查看" })), seal({ stamp: true })));
}

// 到点的提醒。处理过的提醒（在别处点过）同步显示结果。
const handled = new Map();
const RESULT = { done: "已完成", snooze: "1 小时后再提醒", dismiss: "不再提醒" };

export async function feedback(memoryId, action) {
  const res = await post(`/memories/${memoryId}/feedback`, action === "snooze" ? { action, minutes: 60 } : { action });
  for (const slip of handled.get(memoryId) || []) markHandled(slip, action);
  changed();
  return res;
}

function markHandled(slip, action) {
  slip.classList.add("done");
  slip.querySelector(".slip-foot").replaceChildren(h("span", { class: "slip-result", text: RESULT[action] }));
}

export function reminderActions(memoryId) {
  return h("div", { class: "row-actions" },
    btn("完成", busy(() => feedback(memoryId, "done")), { kind: "primary" }),
    btn("晚点再说", busy(() => feedback(memoryId, "snooze"))),
    btn("不用提醒了", busy(() => feedback(memoryId, "dismiss")), { kind: "quiet" }));
}

export function reminderSlip(item) {
  const m = state.memories.get(item.memory_id);
  const hidden = item.sensitive && !state.settings?.channel_private;
  const slip = h("section", { class: "slip reminder", "aria-label": "到时间的提醒" },
    h("div", { class: "slip-top" }, h("span", { text: "到时间了" }), m ? h("span", { text: CATEGORY[m.category] || "" }) : null),
    h("p", { class: "slip-title", text: hidden ? "有一条敏感提醒" : m ? m.title : (item.body || item.text) }),
    !hidden && item.body && m ? h("p", { class: "slip-why", text: item.body }) : null,
    hidden ? h("p", { class: "slip-why", text: "打开设置里的「只有我能看到这个窗口」后才显示内容。" }) : null,
    h("div", { class: "slip-foot" }, reminderActions(item.memory_id)));
  if (!handled.has(item.memory_id)) handled.set(item.memory_id, new Set());
  handled.get(item.memory_id).add(slip);
  return entry("bot", "秘书", slip);
}
