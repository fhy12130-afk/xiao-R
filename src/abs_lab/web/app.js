// 入口：标签页（支持方向键）、设置面板、提醒轮询和浏览器通知。
import { $, api, btn, el } from "./api.js";
import { onChange, post, say, showReminder } from "./chat.js";
import * as P from "./panels.js";

let notify = false;

async function settings() {
  const s = await api("/settings");
  const toggle = (label, key, value, note) => el("div", {}, el("label", { class: "setting" },
    el("input", { type: "checkbox", checked: value, onclick: (ev) => post("/settings", { [key]: ev.target.checked }, "PATCH") }),
    label), note ? el("p", { class: "note" }, note) : null);
  const clear = async () => {
    const typed = prompt("这会删除全部记忆、提醒、原始记录和 Markdown 文件，不能恢复。建议先导出。\n确定要清空，请输入：确认清空所有数据");
    if (typed !== "确认清空所有数据") { say("系统", "没有清空。", "bot"); return; }
    const req = await post("/data/clear");
    if (req && req.action_id) {
      const done = await post(`/action/${req.action_id}/confirm`);
      if (done && done.status === "completed") say("系统", "已清空全部数据。审计日志保留（只有编号和动作）。", "bot");
    }
  };
  return el("div", {},
    el("h2", {}, "隐私"),
    toggle("这个窗口只有我自己能看到（私密通道）", "channel_private", s.channel_private,
      "关掉后，敏感记忆的内容不会显示出来（比如投屏、和别人一起看屏幕时）。"),
    toggle("允许把健康、过敏相关的内容发给云端模型", "llm_share_sensitive", s.llm_share_sensitive,
      s.llm ? "默认关闭。密码、证件号无论如何都不会发。" : "当前没有配置模型，这个开关暂时不起作用。"),
    el("h2", {}, "提醒通知"),
    el("div", { class: "row" }, btn(notify ? "已开启浏览器通知" : "开启浏览器通知", async (ev) => {
      if (!("Notification" in window)) return say("系统", "这个浏览器不支持通知。", "bot");
      notify = (await Notification.requestPermission()) === "granted";
      ev.target.textContent = notify ? "已开启浏览器通知" : "通知被拒绝，请在浏览器设置里允许";
    })),
    el("p", { class: "note" }, "页面在后台时用系统通知提醒你。敏感提醒的通知只显示「有一条敏感提醒」。"),
    el("h2", {}, "Obsidian"),
    el("p", { class: "note" }, `Markdown 镜像目录：${s.vault_dir}。可以在 Obsidian 里改标题、原话、due 时间，或勾选「完成」；`
      + "删掉文件会发起删除请求。要放进你的 vault，启动前设置环境变量 ABS_VAULT_DIR。"),
    el("div", { class: "row" }, btn("立即读回修改", () => post("/vault/sync").then((d) =>
      d && say("系统", d.notes.length ? d.notes.join("\n") : "没有新的修改。", "bot")))),
    el("h2", {}, "数据"),
    el("p", { class: "note" }, `数据目录：${s.data_dir}`),
    el("div", { class: "row" },
      btn("导出全部数据（JSON）", () => post("/data/export").then((d) =>
        d && d.result && say("系统", `已导出 ${d.result.memories} 条记忆到 ${d.result.path}。文件包含敏感内容，请妥善保管。`, "bot"))),
      btn("清空全部数据", clear, "danger")),
    el("h2", {}, "风险策略（只能改代码，不能在这里改）"),
    el("table", {}, el("tbody", {}, Object.entries(s.risk_table).map(([k, v]) => el("tr", {}, el("td", {}, k), el("td", {}, v))))));
}

const PANELS = { pending: P.pending, memories: P.memories, reminders: P.reminders, people: P.people,
  brief: P.brief, audit: P.audit, plugins: P.plugins, settings };
const tabs = [...document.querySelectorAll("[role=tab]")];
let current = "pending";

function select(tab) {
  current = tab.dataset.tab;
  tabs.forEach((t) => { t.setAttribute("aria-selected", String(t === tab)); t.tabIndex = t === tab ? 0 : -1; });
  $("#panel").setAttribute("aria-labelledby", tab.id);
  refresh();
}
tabs.forEach((t, i) => {
  t.addEventListener("click", () => select(t));
  t.addEventListener("keydown", (ev) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key];
    if (step) { const next = tabs[(i + step + tabs.length) % tabs.length]; next.focus(); select(next); }
  });
});

async function refresh() {
  try { $("#panel").replaceChildren(await PANELS[current]()); }
  catch (e) { $("#panel").replaceChildren(el("p", { class: "err" }, e.message)); }
}
onChange(() => current !== "settings" && refresh());
$("#panel").addEventListener("refresh", refresh);

async function poll() {
  try {
    const d = await api("/surface");
    d.items.forEach((r) => {
      showReminder(r);
      if (notify && document.hidden) new Notification("AI 后台秘书", { body: r.sensitive ? "有一条敏感提醒" : r.text.split("\n")[0] });
    });
    if (d.items.length) refresh();
  } catch (e) { /* 服务暂时不可用时静默，下次再试 */ }
}

async function init() {
  const s = await api("/settings");
  $("#mode").textContent = s.llm ? "已连接模型" : "离线规则模式";
  $("#proactivity").value = s.proactivity;
  s.personas.forEach((p) => $("#persona").append(el("option", { value: p }, p)));
  $("#persona").value = s.persona;
  $("#proactivity").addEventListener("change", (e) => post("/settings", { proactivity: e.target.value }, "PATCH")
    .then((d) => d && d.messages.forEach((m) => say("系统", m, "bot"))));
  $("#persona").addEventListener("change", (e) => post("/settings", { persona: e.target.value }, "PATCH")
    .then((d) => d && d.messages.forEach((m) => say("秘书", m, "bot"))));
  say("秘书", "你好。告诉我要记住的事、答应别人的事或要提醒的事。新识别出的内容会先等你确认，确认后才保存。", "bot");
  refresh();
  poll();
  setInterval(poll, 15000);
}
init();
