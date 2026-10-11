// 一条记忆的文档页：标题、印章、事实、原话、Markdown 文件、操作。
import { actionError, del, patch, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { CATEGORY, KIND, RECURRENCE, STATUS, concealed, isOverdue, titleOf, vaultPath, when } from "./format.js";
import { changed } from "./store.js";
import { btn, busy, copyText, facts, field, h, icon, seal, toast } from "./ui.js";

export function renderDoc(m, { onDeleted }) {
  const doc = h("article", { class: "doc", "aria-label": titleOf(m) });
  const hidden = concealed(m);
  const confirmed = m.confirmed_at && m.status !== "pending_confirm";
  const head = h("div", { class: "doc-head" }, h("h2", { class: "doc-title", text: titleOf(m) }),
    confirmed ? h("div", { class: "doc-seal" }, seal({ size: "lg" }), h("span", { text: `记于${when(m.confirmed_at, false)}` }))
      : h("div", { class: "doc-seal" }, h("span", { class: "seal-slot", "aria-hidden": "true" }), h("span", { text: STATUS[m.status] })));

  const time = m.due_at && !hidden ? when(m.due_at, m.due_has_time) : "";
  const list = facts([
    ["类型", CATEGORY[m.category] || m.category],
    ["时间", time],
    ["重复", m.recurrence ? RECURRENCE[m.recurrence] : ""],
    ["涉及", hidden ? "" : m.counterpart || ""],
    ["敏感", m.sensitivity === "sensitive" ? "敏感：不写进 Markdown 文件，默认不发给云端模型" : "一般"],
    ["状态", STATUS[m.status] + (isOverdue(m) ? "，已经过期" : "")],
    ["来源", m.origin === "passive" ? `被动来源 ${m.plugin_id || ""}` : `对话，${when(m.created_at)}`],
  ]);

  const quote = hidden ? h("p", { class: "doc-quote muted" }, "内容已隐藏。打开", h("a", { href: "#/settings", text: "设置" }), "里的「只有我能看到这个窗口」后才显示。")
    : h("blockquote", { class: "doc-quote" }, h("span", { class: "doc-quote-label", text: "原话" }), m.content,
      m.source_text && m.source_text !== m.content && m.source_text !== "[已删除]"
        ? h("span", { class: "note", style: null }, `\n完整的话：「${m.source_text}」`) : null);

  const path = vaultPath(m);
  const file = ["active", "done"].includes(m.status) && m.sensitivity === "normal" && path
    ? h("p", { class: "doc-file" }, h("span", { text: "Markdown 文件" }), h("code", { text: path }),
      h("button", { type: "button", class: "btn-link", onclick: () => copyText(path, "已复制文件路径。") }, icon("copy"), " 复制路径"))
    : h("p", { class: "doc-file", text: m.sensitivity === "sensitive" ? "敏感记忆不写成文件。"
      : m.status === "pending_confirm" ? "确认之后会写成 Markdown 文件，可以在 Obsidian 里修改。" : "暂停或取消的记忆不写成文件。" });

  const actions = h("div", { class: "row-actions" });
  if (m.status === "pending_confirm") {
    actions.append(btn("记下", busy(async () => { toast((await post(`/memories/${m.id}/confirm`)).message); await changed(); }), { kind: "primary" }),
      btn("忽略", busy(async () => { await post(`/memories/${m.id}/reject`); toast("好的，这条不记。"); onDeleted(); await changed(); })));
  } else {
    actions.append(btn("修改", () => edit()));
    if (m.status === "active") actions.append(btn("暂停", busy(() => update({ status: "paused" }))));
    if (m.status === "paused") actions.append(btn("恢复", busy(() => update({ status: "active" }))));
    if (m.kind === "commitment" && m.status === "active") actions.append(btn("标为完成", busy(async () => {
      toast((await post(`/memories/${m.id}/feedback`, { action: "done" })).message); await changed();
    })));
    actions.append(btn(m.sensitivity === "sensitive" ? "标为一般" : "标为敏感",
      busy(() => update({ sensitivity: m.sensitivity === "sensitive" ? "normal" : "sensitive" })), { kind: "quiet" }),
    btn("删除", busy(remove), { kind: "danger" }));
  }

  async function update(body) {
    const res = await patch(`/memories/${m.id}`, body);
    if (res.message) toast(res.message);
    await changed();
  }

  async function remove() {
    const ok = await confirmDialog({ title: `删除 #${m.handle}？`, confirmLabel: "删除", danger: true,
      body: "会删除这条记忆、它的提醒和 Markdown 文件，原话改成「[已删除]」。删除后不能恢复。" });
    if (!ok) return;
    const req = await del(`/memories/${m.id}`);
    const done = await post(`/action/${req.action_id}/confirm`);
    const failed = actionError(done);
    if (failed) throw new Error(failed);
    toast(`已删除 #${m.handle}。`);
    onDeleted();
    await changed();
  }

  function edit() {
    const title = h("input", { class: "input", value: m.title, maxlength: "40" });
    const content = h("textarea", { class: "textarea", rows: "3", value: m.content });
    const due = m.kind === "commitment" ? h("input", { class: "input", placeholder: "例如：周六下午3点（不改就留空）" }) : null;
    const error = h("p", { class: "field-error", role: "alert" });
    const form = h("form", { class: "slip-edit", onsubmit: busy(async (event) => {
      event.preventDefault();
      const body = {};
      if (content.value.trim() && content.value.trim() !== m.content) body.content = content.value.trim();
      if (title.value.trim() && (title.value.trim() !== m.title || body.content)) body.title = title.value.trim();
      if (due && due.value.trim()) body.due = due.value.trim();
      if (!Object.keys(body).length) { form.replaceWith(actions); return; }
      const res = await patch(`/memories/${m.id}`, body);
      if (/没听懂/.test(res.message || "")) { error.textContent = res.message; return; }
      toast(res.message || "已保存。");
      await changed();
    }) }, field("标题", title), field("原话", content), due ? field("新的时间", due) : null, error,
    h("div", { class: "row-actions" }, btn("保存", null, { kind: "primary", type: "submit" }), btn("取消", () => form.replaceWith(actions))));
    actions.replaceWith(form);
    title.focus();
  }

  doc.append(h("p", { class: "doc-crumb", text: `${KIND[m.kind] || ""} #${m.handle}` }), head, list, quote, file, actions);
  return doc;
}
