// 右侧面板：待确认、记忆（搜索、编辑）、提醒、人物、简报、统计与日志。
import { api, btn, el, fmt, meta } from "./api.js";
import { post, reminderRow, say } from "./chat.js";

let query = "";
const sensBtn = (m) => btn(m.sensitivity === "sensitive" ? "标为一般" : "标为敏感", () =>
  post(`/memories/${m.id}`, { sensitivity: m.sensitivity === "sensitive" ? "normal" : "sensitive" }, "PATCH"));

function editForm(m, card) {
  const field = (label, name, value, multi) => el("label", {}, label,
    el(multi ? "textarea" : "input", { name, type: "text", value: multi ? false : value || "", rows: multi ? 2 : false },
      multi ? value : null));
  const form = el("form", { class: "edit", onsubmit: async (ev) => {
    ev.preventDefault();
    const f = new FormData(form);
    const body = {};
    if (f.get("title") !== m.title) body.title = f.get("title");
    if (f.get("content") !== m.content) body.content = f.get("content");
    if (f.get("due")) body.due = f.get("due");
    await post(`/memories/${m.id}`, body, "PATCH");
  } },
  field("标题", "title", m.title), field("原话", "content", m.content, true),
  m.kind === "commitment" ? field("新的时间（可以写「周六下午3点」，留空不改）", "due", "") : null,
  el("div", { class: "row" }, el("button", { type: "submit", class: "primary" }, "保存"),
    btn("取消", () => form.remove())));
  card.append(form);
  form.querySelector("input").focus();
}

export async function pending() {
  const d = await api("/inbox");
  if (!d.items.length) return el("p", {}, "没有等待确认的内容。新识别出的事情会先出现在这里，你确认后才会保存。");
  return el("ul", { class: "cards" }, d.items.map((a) => {
    const high = a.risk === "high" || a.risk === "critical";
    const card = el("li", { class: "card" }, el("strong", {}, a.title),
      el("div", { class: "meta" }, `${a.kind} · ${a.risk} · ${a.presentation}`),
      el("div", { class: "src" }, a.reason || "来自主动消息"),
      high ? el("p", { class: "warn" }, "高风险内容需要明确点击确认，按回车不会确认。") : el("p", { class: "src" }, a.detail || ""),
      el("div", { class: "row" },
        btn("保存", () => post(`/approvals/${a.id}`, { decision: "approve" }), "primary"),
        btn("忽略", () => post(`/approvals/${a.id}`, { decision: "reject" }))));
    return card;
  }));
}

export async function memories() {
  const d = await api(`/memories?status=active,paused&q=${encodeURIComponent(query)}`);
  const list = el("ul", { class: "cards" }, d.items.filter((m) => query || m.status !== "pending_confirm").map((m) => {
    const card = el("li", { class: "card" }, el("strong", {}, `#${m.handle} ${m.title}`),
      el("div", { class: "meta" }, meta(m)), el("div", { class: "src" }, `来源：「${m.source_text || m.content}」`));
    card.append(el("div", { class: "row" },
      btn("编辑", () => card.querySelector("form") || editForm(m, card)),
      m.status === "paused" ? btn("恢复", () => post(`/memories/${m.id}`, { status: "active" }, "PATCH"))
        : btn("暂停", () => post(`/memories/${m.id}`, { status: "paused" }, "PATCH")),
      sensBtn(m),
      btn("删除", () => {
        if (confirm(`删除是高风险操作：会删掉 #${m.handle}、它的提醒和 Markdown 文件，原话改成「[已删除]」。确定删除吗？`))
          post(`/memories/${m.id}?confirm=true`, null, "DELETE").then((r) => r && say("秘书", `已删除 #${m.handle}。`, "bot"));
      }, "danger")));
    return card;
  }));
  const input = el("input", { type: "search", value: query, placeholder: "搜索标题、原话、人物", "aria-label": "搜索记忆" });
  const form = el("form", { class: "search", role: "search", onsubmit: (ev) => {
    ev.preventDefault(); query = input.value.trim(); form.dispatchEvent(new CustomEvent("refresh", { bubbles: true }));
  } }, input, el("button", { type: "submit" }, "搜索"), query ? btn("清除", () => { query = "";
    form.dispatchEvent(new CustomEvent("refresh", { bubbles: true })); }) : null);
  const empty = el("p", {}, query ? `没有找到和「${query}」有关的记忆。` : "还没有记忆。");
  return el("div", {}, form, d.items.length ? list : empty,
    el("p", { class: "note" }, `Markdown 镜像（可在 Obsidian 里改）：${d.vault_dir}`));
}

export async function reminders() {
  const d = await api("/reminders");
  const box = el("div", {}, el("h2", {}, "等你处理的提醒"));
  if (!d.awaiting_reaction.length) box.append(el("p", {}, "没有。"));
  d.awaiting_reaction.forEach((r) => box.append(el("div", { class: "card" }, el("div", {}, r.reason), reminderRow(r))));
  box.append(el("h2", {}, "已安排的提醒"));
  if (!d.upcoming.length) box.append(el("p", {}, "没有。"));
  d.upcoming.forEach((r) => box.append(el("div", { class: "card" },
    el("strong", {}, fmt(r.fire_at)), el("div", { class: "src" }, r.reason))));
  return box;
}

export async function people() {
  const d = await api("/people");
  if (!d.items.length) return el("p", {}, "还没有记下和别人有关的事。说「我妈不吃辣」「我答应小王周五交报告」就会出现在这里。");
  return el("div", {}, d.items.map((g) => el("div", { class: "card" }, el("strong", {}, g.name),
    el("ul", {}, g.memories.map((m) => el("li", {}, `#${m.handle} ${m.title}`, el("span", { class: "note" }, ` · ${meta(m)}`)))))));
}

export async function brief() {
  const d = await api("/brief");
  return el("div", {}, el("h2", {}, `${d.title}：${d.summary}`),
    d.sections.map((s) => el("div", {}, el("h2", {}, s.title), el("ul", {}, s.items.map((i) => el("li", {}, i.text))))));
}

export async function audit() {
  const [s, a] = await Promise.all([api("/stats"), api("/audit?limit=60")]);
  const pct = (v) => (v === null ? "暂无" : Math.round(v * 100) + "%");
  return el("div", {}, el("h2", {}, "第一阶段验收"),
    el("ul", {}, el("li", {}, `确认率 ${pct(s.confirm_rate)}（提议 ${s.proposals}，确认 ${s.confirmed}；目标 40% 以上）`),
      el("li", {}, `提醒 ${s.reminders_fired} 次，被说「不用了」的比例 ${pct(s.dismiss_rate)}（目标 20% 以下）`),
      el("li", {}, `高风险动作未经确认就执行：${s.high_risk_executed_without_confirmation} 次（必须为 0）`)),
    el("h2", {}, "审计日志（只记编号和动作，不记正文）"),
    el("table", {}, el("thead", {}, el("tr", {}, ["时间", "事件", "对象", "详情"].map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", {}, a.items.map((x) => el("tr", {}, el("td", {}, x.ts ? fmt(x.ts) : ""), el("td", {}, x.event),
        el("td", {}, x.ref_id || ""), el("td", {}, JSON.stringify(x.detail)))))));
}

/**
 * M3 插件中心：安装只接受用户在本机明确输入的插件目录，授权始终由
 * 单独的确认按钮触发。清单权限从 API 返回的 manifest 摘要读取，并通过
 * textContent 渲染，插件元数据不能注入页面 HTML。
 */
export async function plugins() {
  const data = await api("/plugins");
  const path = el("input", { type: "text", placeholder: "plugins/obsidian_folder", "aria-label": "插件目录" });
  const form = el("form", { class: "plugin-install", onsubmit: async (ev) => {
    ev.preventDefault();
    const value = path.value.trim();
    if (!value) { say("插件", "请输入本机插件目录。", "err"); return; }
    await post("/plugins/install", { path: value });
  } }, path, el("button", { type: "submit", class: "primary" }, "安装插件"));
  const root = el("div", {}, el("h2", {}, "插件中心"),
    el("p", { class: "note" }, "插件只读取清单声明的权限。安装后请逐个检查权限摘要，再明确授权；路径在运行 Core 的本机上解析。"),
    form);
  if (!data.items.length) {
    root.append(el("p", {}, "还没有安装插件。"));
    return root;
  }
  root.append(...data.items.map(renderPlugin));
  return root;
}

function renderPlugin(plugin) {
  const health = plugin.health || {};
  const card = el("article", { class: "card plugin-card" },
    el("h3", {}, `${plugin.name || plugin.id} · ${plugin.version}`),
    el("div", { class: "meta" }, `${plugin.id} · ${Array.isArray(plugin.kind) ? plugin.kind.join(" / ") : ""}`),
    el("div", { class: "src" }, `状态：${health.status || "stopped"} · ${plugin.authorized ? "已授权" : "未授权"}`),
    el("div", { class: "src" }, `清单摘要：${plugin.digest || "未知"}`));
  const permissions = plugin.permissions || {};
  const entries = Object.entries(permissions).flatMap(([area, values]) =>
    (Array.isArray(values) ? values : []).map((value) => `${area}.${value}`));
  card.append(el("p", { class: "note" }, entries.length ? "清单声明的权限：" + entries.join("、") : "清单未声明额外权限。"));
  const tools = (plugin.tools || []).map((tool) => `${tool.name}（${tool.category}）`).join("、");
  if (tools) card.append(el("p", { class: "note" }, `工具：${tools}`));
  const actions = el("div", { class: "row" });
  const grant = btn(plugin.authorized ? "已授权" : "授权清单权限", async () => {
    if (plugin.authorized) return;
    if (!confirm(`确认授权插件「${plugin.name || plugin.id}」声明的全部权限？`)) return;
    await post(`/plugins/${encodeURIComponent(plugin.id)}/grant`, { granted: permissions });
  }, "primary");
  grant.disabled = Boolean(plugin.authorized);
  actions.append(grant,
    btn("停用并撤销授权", async () => {
      if (!confirm(`停用插件「${plugin.name || plugin.id}」并撤销授权？`)) return;
      await post(`/plugins/${encodeURIComponent(plugin.id)}/disable`);
    }, "danger"));
  card.append(actions);
  return card;
}
