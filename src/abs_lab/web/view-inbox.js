// 收件箱：所有等你决定的事。被动来源（日历、笔记文件夹）发现的事只出现在这里。
import { post, get } from "./api.js";
import { factsOf } from "./chat-items.js";
import { confirmDialog } from "./dialog.js";
import { CATEGORY, concealed, titleOf } from "./format.js";
import { changed, dedupeCards, loadMemories, on, state } from "./store.js";
import { add, btn, busy, empty, h, pageHead, riskTag, seal, tag } from "./ui.js";

const GROUPS = [["save", "要不要记下"], ["plan", "要不要执行"], ["profile", "画像建议"]];

export async function mount(root) {
  const count = h("span", { class: "sub" });
  const body = h("div", { class: "page-body" });
  root.append(pageHead("收件箱", count), body);

  async function render() {
    const [{ items }] = await Promise.all([get("/inbox"), loadMemories()]);
    const cards = dedupeCards(items);
    count.textContent = cards.length ? `${cards.length} 件等你决定` : "";
    if (!cards.length) {
      body.replaceChildren(empty("没有等你决定的事",
        "对话里识别出的事会直接在对话里出便签。日历、笔记文件夹这些被动来源发现的事，会先放在这里，你确认了才保存。"));
      return;
    }
    body.replaceChildren(h("div", { class: "stack narrow" }, GROUPS.map(([kind, label]) => {
      const group = cards.filter((c) => c.kind === kind);
      return group.length ? h("section", { class: "stack" }, h("h2", { class: "group-title", text: label }), group.map(card)) : null;
    })));
  }

  await render();
  return { unmount: on("data", render) };
}

function why(c, m) {
  if (m && concealed(m)) return "来源内容属于敏感信息，已隐藏。";
  const found = c.reason.match(/^来自(主动消息|被动来源)：([\s\S]*)$/);
  if (!found) return c.reason;
  const from = found[1] === "主动消息" ? "对话" : m?.plugin_id ? `插件 ${m.plugin_id}` : "被动来源";
  return `来自${from}：「${found[2]}」`;
}

function card(c) {
  const m = c.kind === "save" ? state.memories.get(c.payload_ref) : null;
  const kindLabel = c.kind === "save" ? (m ? CATEGORY[m.category] || "记忆" : "记忆") : c.kind === "plan" ? "任务计划" : "画像";
  const title = c.kind === "save" ? titleOf(m || { title: c.title }) : c.detail || c.title;
  const slip = h("section", { class: "slip", "aria-label": `${kindLabel}：${title}` });
  const act = (label, decision, kind) => btn(label, busy(() => decide(c, m, decision, slip)), { kind });
  const actions = h("div", { class: "row-actions" });
  if (c.kind === "save") actions.append(act("记下", "approve", "primary"), act("忽略", "reject"));
  if (c.kind === "plan") actions.append(act("批准执行", "approve", "primary"), act("不执行", "reject"),
    h("a", { href: `#/tasks/${c.payload_ref}`, text: "查看计划" }));
  if (c.kind === "profile") actions.append(act("采纳", "approve", "primary"), act("不采纳", "reject"));
  return add(slip, [
    h("div", { class: "slip-top" }, h("span", { text: kindLabel }),
      c.kind === "save" && m?.origin === "passive" ? tag("被动来源", "accent") : null, riskTag(c.risk)),
    h("p", { class: "slip-title", text: title }),
    m ? factsOf(m) : null,
    h("p", { class: "slip-why", text: why(c, m) }),
    h("div", { class: "slip-foot" }, actions, c.kind === "save" ? h("span", { class: "seal-slot", "aria-hidden": "true" }) : null)]);
}

async function decide(c, m, decision, slip) {
  if (c.kind === "plan" && decision === "approve" && c.risk === "high") {
    const ok = await confirmDialog({ title: "批准这个计划？", confirmLabel: "批准执行",
      body: `${c.detail}\n\n计划里有高风险的步骤。批准后会立即执行。` });
    if (!ok) return;
  }
  const res = await post(`/approvals/${c.id}`, { decision });
  const status = res.approval.status;
  const foot = slip.querySelector(".slip-foot");
  if (status === "approved" || status === "edited") {
    if (c.kind === "save") {
      const note = ((res.message || "").match(/会在[^。]*提醒你。/) || [""])[0];
      foot.replaceChildren(h("div", { class: "sealed-text" }, h("strong", { text: m ? `已记下 #${m.handle}` : "已记下" }),
        note ? h("span", { class: "note", text: note }) : null), seal({ stamp: true }));
    } else if (c.kind === "plan") {
      foot.replaceChildren(h("span", { class: "slip-result" }, "已批准。", h("a", { href: `#/tasks/${c.payload_ref}`, text: "查看结果" })));
    } else foot.replaceChildren(h("span", { class: "slip-result", text: "已采纳" }));
    slip.classList.add("done");
  } else {
    const text = status === "expired" ? "这张卡片已经过期" : { save: "已忽略", plan: "不执行", profile: "不采纳" }[c.kind];
    foot.replaceChildren(h("span", { class: "slip-result", text }));
    slip.classList.add("dimmed");
  }
  setTimeout(changed, 900);  // 先让结果停留一下，再刷新列表
}
