// 对话里的任务便签和「依据」链接。
import { get, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { COMPLEXITY, TASK_STATUS, titleOf } from "./format.js";
import { changed, state } from "./store.js";
import { add, btn, busy, h, riskTag, tag } from "./ui.js";

export function taskSlip(task, card) {
  const slip = h("section", { class: "slip", "aria-label": `任务：${task.request}` });
  const render = (t, c) => {
    const plan = t.plan || {};
    const top = h("div", { class: "slip-top" }, h("span", { text: "任务" }),
      tag(COMPLEXITY[t.complexity] || t.complexity), tag(TASK_STATUS[t.status] || t.status, t.status === "failed" ? "high" : ""),
      plan.risk_ceiling ? riskTag(plan.risk_ceiling) : null);
    const body = [top, h("p", { class: "slip-title", text: t.request })];
    if (plan.summary) body.push(h("p", { class: "slip-why", text: plan.summary }));
    if (plan.questions?.length) body.push(h("p", { class: "slip-quote", text: plan.questions.join("\n") }));
    if (t.report?.summary) body.push(h("p", { class: "slip-quote", text: t.report.summary }));
    const actions = h("div", { class: "row-actions" });
    if (c && c.status === "pending" && t.status === "awaiting_approval") {
      actions.append(btn("批准执行", busy(() => decide(t, c, "approve")), { kind: "primary" }),
        btn("不执行", busy(() => decide(t, c, "reject"))));
    }
    actions.append(h("a", { href: `#/tasks/${t.id}`, text: "查看详情" }));
    body.push(h("div", { class: "slip-foot" }, actions));
    slip.replaceChildren(...body);
  };
  async function decide(t, c, decision) {
    if (decision === "approve" && c.risk === "high") {
      const ok = await confirmDialog({ title: "批准这个计划？", confirmLabel: "批准执行",
        body: `${t.plan?.summary || t.request}\n\n计划里有高风险的步骤。批准后会立即执行。` });
      if (!ok) { slip.querySelectorAll("button").forEach((b) => { b.disabled = false; }); return; }
    }
    await post(`/approvals/${c.id}`, { decision });
    const fresh = await get(`/tasks/${t.id}`);
    render(fresh.task, null);
    changed();
  }
  render(task, card);
  return slip;
}

// 「依据」：回答用到的记忆，点开是这条记忆的文档。
export function refsRow(label, ids) {
  const unique = [...new Set(ids.filter(Boolean))];
  if (!unique.length) return null;
  const links = unique.map((id) => {
    const m = state.memories.get(id);
    return h("a", { href: `#/memories/${id}`, text: m ? `#${m.handle} ${titleOf(m)}` : "查看记忆" });
  });
  return add(h("p", { class: "sources" }), [h("span", { text: label }), links]);
}
