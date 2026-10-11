// 任务：交代给秘书去做的事。多步的任务先出计划，你批准后才执行。
import { get, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { COMPLEXITY, TASK_STATUS, when } from "./format.js";
import { changed, on } from "./store.js";
import { btn, busy, empty, facts, h, pageHead, riskTag, tag, toast } from "./ui.js";

const STEP = { waiting: "等待", running: "进行中", done: "完成", failed: "失败", skipped: "跳过" };

export async function mount(root, param) {
  let selected = param, tasks = [], cards = [];
  const input = h("input", { class: "input", maxlength: "4000", placeholder: "例如：把明天的安排整理一下", "aria-label": "新任务" });
  const form = h("form", { class: "task-new", onsubmit: busy(async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    const res = await post("/tasks", { request: text });
    input.value = "";
    location.hash = `#/tasks/${res.task.id}`;
    await changed();
  }) }, input, btn("交给秘书", null, { kind: "primary", type: "submit" }));
  const list = h("div", { class: "list-scroll" });
  const detail = h("div", { class: "detail-pane" });
  root.append(pageHead("任务"), h("div", { class: "split" },
    h("section", { class: "list-pane", "aria-label": "任务列表" },
      h("div", { class: "list-tools" }, form, h("p", { class: "note", text: "简单的事会马上做完；需要多步的，秘书先给出计划，你批准后才执行。" })), list),
    detail));

  async function load() {
    const [t, a] = await Promise.all([get("/tasks"), get("/approvals?status=pending")]);
    tasks = t.items;
    cards = a.items.filter((c) => c.kind === "plan");
    render();
  }

  function render() {
    list.replaceChildren(...(tasks.length ? tasks.map((t) => h("a", {
      class: "row", href: `#/tasks/${t.id}`, "aria-current": t.id === selected ? "true" : null,
    }, h("span", { class: "row-title", text: t.request }),
    h("span", { class: "row-sub" }, h("span", { text: TASK_STATUS[t.status] || t.status }),
      h("span", { text: COMPLEXITY[t.complexity] || "" }), h("span", { class: "grow" }), h("span", { text: when(t.created_at) }))))
      : [empty("还没有交代过任务", "在上面写一件要秘书去做的事。")]));
    const t = tasks.find((x) => x.id === selected);
    detail.replaceChildren(t ? doc(t) : h("div", { class: "placeholder" }, h("p", { text: "选一个任务查看计划和结果。" })));
  }

  function doc(t) {
    const plan = t.plan || {}, report = t.report;
    const card = cards.find((c) => c.payload_ref === t.id);
    const actions = h("div", { class: "row-actions" });
    if (card && t.status === "awaiting_approval") actions.append(btn("批准执行", busy(() => decide(t, card, "approve")), { kind: "primary" }),
      btn("不执行", busy(() => decide(t, card, "reject"))));
    if (["planning", "awaiting_approval", "running"].includes(t.status)) actions.append(btn("取消任务", busy(async () => {
      await post(`/tasks/${t.id}/cancel`); toast("任务已取消。"); await changed();
    }), { kind: "danger" }));
    if (t.status === "failed") actions.append(btn("重试", busy(async () => {
      const res = await post(`/tasks/${t.id}/retry`); location.hash = `#/tasks/${res.task.id}`; await changed();
    }), { kind: "primary" }));
    return h("article", { class: "doc" },
      h("p", { class: "doc-crumb", text: `任务，${when(t.created_at)}` }),
      h("div", { class: "doc-head" }, h("h2", { class: "doc-title", text: t.request })),
      h("p", { class: "tag-row" }, tag(TASK_STATUS[t.status] || t.status, t.status === "failed" ? "high" : ""),
        tag(COMPLEXITY[t.complexity] || t.complexity), plan.risk_ceiling ? riskTag(plan.risk_ceiling) : null),
      plan.summary ? h("p", { class: "doc-quote", text: plan.summary }) : null,
      plan.questions?.length ? h("div", { class: "stack" }, h("h3", { class: "group-title", text: "秘书需要你补充" }),
        h("p", { class: "doc-quote", text: plan.questions.join("\n") }), h("p", { class: "note", text: "在对话里回答，或者把补充写进新任务。" })) : null,
      plan.subtasks?.length ? h("section", { class: "stack" }, h("h3", { class: "group-title", text: "步骤" }),
        h("ol", { class: "steps" }, plan.subtasks.map((s) => h("li", { class: "step" }, h("div", { class: "stack" },
          h("span", { text: s.goal }), facts([["状态", STEP[s.status] || s.status], ["工具", (s.tools || []).join("、")],
            ["结果", s.result?.summary || ""]], true)))))) : null,
      report ? h("section", { class: "stack" }, h("h3", { class: "group-title", text: "结果" }),
        h("p", { class: "doc-quote", text: report.summary }),
        report.pending_approvals?.length ? h("p", { class: "note", text: `还有 ${report.pending_approvals.length} 项等你确认。` }) : null) : null,
      actions);
  }

  async function decide(t, card, decision) {
    if (decision === "approve" && card.risk === "high") {
      const ok = await confirmDialog({ title: "批准这个计划？", confirmLabel: "批准执行",
        body: `${t.plan?.summary || t.request}\n\n计划里有高风险的步骤。批准后会立即执行。` });
      if (!ok) return;
    }
    await post(`/approvals/${card.id}`, { decision });
    await changed();
  }

  await load();
  const off = on("data", load);
  return { update(next) { selected = next; render(); detail.scrollTop = 0; }, unmount: off };
}
