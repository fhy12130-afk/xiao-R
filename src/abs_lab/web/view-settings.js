// 设置：交互、隐私、通知、Obsidian、模型、数据、统计与日志、风险策略、关于。改动立刻生效。
import { actionError, get, patch, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { PROACTIVITY, personaName } from "./format.js";
import { changed, loadSettings } from "./store.js";
import { btn, busy, copyText, h, pageHead, toast } from "./ui.js";

const RISK_LABEL = {
  "message.draft": "写回复草稿", "notify.user": "通知你", "calendar.export_ics": "导出日历", "data.export": "导出数据",
  "memory.delete": "删除记忆", "data.delete_all": "清空全部数据", "message.send": "替你发消息", "payment.pay": "付款",
  "post.publish": "发布内容", "device.unlock": "开锁",
};
const LEVEL = { low: "直接做", medium: "你要求的直接做，秘书提议的先问你", high: "必须你确认", critical: "已禁用" };

export async function mount(root) {
  const body = h("div", { class: "page-body" });
  root.append(pageHead("设置"), body);

  const row = (title, note, control) => h("div", { class: "set-row" },
    h("div", { class: "set-text" }, h("span", { text: title }), note ? h("span", { class: "note" }, note) : null), control || null);
  const section = (title, ...rows) => h("section", {}, h("h2", { text: title }), ...rows);
  const toggle = (checked, onchange, disabled = false) => {
    const box = h("input", { type: "checkbox", class: "switch", role: "switch", checked, disabled });
    box.addEventListener("change", () => onchange(box));
    return box;
  };
  async function save(body, done) {
    try {
      const res = await patch("/settings", body);
      await loadSettings();
      toast(done || (res.messages || []).filter(Boolean).join("\n") || "已保存。");
      await changed();
    } catch (error) { toast(error.message, { tone: "error" }); }
    await render();
  }

  async function render() {
    const s = await loadSettings();
    const [stats, health] = await Promise.all([get("/stats"), get("/health")]);
    const pct = (v) => (v === null || v === undefined ? "暂无" : `${Math.round(v * 100)}%`);
    const proactive = h("div", { class: "seg", role: "radiogroup", "aria-label": "主动程度" },
      Object.entries(PROACTIVITY).map(([value, [label]]) => h("label", {},
        h("input", { type: "radio", name: "proactivity", value, checked: s.proactivity === value }), h("span", { text: label }))));
    proactive.addEventListener("change", (e) => save({ proactivity: e.target.value }, `主动程度：${PROACTIVITY[e.target.value][0]}。`));
    const persona = h("select", { class: "select", value: s.persona, "aria-label": "说话风格", style: null },
      s.personas.map((p) => h("option", { value: p, text: personaName(p) })));
    persona.addEventListener("change", () => save({ persona: persona.value }, `说话风格：${personaName(persona.value)}。`));
    const models = Object.entries(health.models || {}).filter(([, v]) => v.enabled).map(([k, v]) => `${k}：${v.model}`);
    const audit = h("details", {}, h("summary", { text: "审计日志（最近 60 条）" }));
    audit.addEventListener("toggle", async () => {
      if (!audit.open || audit.dataset.loaded) return;
      const { items } = await get("/audit?limit=60");
      audit.dataset.loaded = "1";
      audit.append(h("table", { class: "plain" }, h("thead", {}, h("tr", {}, ["时间", "事件", "对象"].map((t) => h("th", { scope: "col", text: t })))),
        h("tbody", {}, items.map((x) => h("tr", {}, h("td", { text: x.ts || "" }), h("td", { text: x.event }), h("td", { text: x.ref_id || "" }))))));
    });

    body.replaceChildren(h("div", { class: "settings" },
      section("交互",
        row("主动程度", PROACTIVITY[s.proactivity]?.[1], proactive),
        row("说话风格", "只改变语气，不改变什么时候提醒、要不要问你。", persona)),
      section("隐私",
        row("只有我能看到这个窗口", "关掉后，敏感记忆的标题和原话一律隐藏。投屏或和别人一起看屏幕时关掉。",
          toggle(s.channel_private, (box) => save({ channel_private: box.checked }))),
        row("允许把健康、过敏相关的内容发给云端模型", s.llm ? "默认关闭。密码、证件号无论如何都不会发。" : "现在没有连接模型，这一项不起作用。",
          toggle(s.llm_share_sensitive, (box) => save({ llm_share_sensitive: box.checked }), !s.llm))),
      section("通知", notifications()),
      section("Obsidian",
        row("Markdown 文件夹", h("code", { text: s.vault_dir }), h("div", { class: "row-actions" },
          btn("复制路径", () => copyText(s.vault_dir)), btn("立即读回修改", busy(async () => {
            const res = await post("/vault/sync");
            toast(res.notes.length ? res.notes.join("\n") : "没有新的修改。");
            await changed();
            await render();
          })))),
        h("p", { class: "note", text: "确认过的一般记忆会写成 Markdown 文件。在 Obsidian 里可以改标题、原话、due 时间，或勾选「完成」，秘书会读回来；删掉文件会先问你要不要删除这条记忆。要换到你的 vault 里，在配置文件里设置 ABS_VAULT_DIR。" })),
      section("模型",
        row(s.llm ? "已连接云端模型" : "本机规则模式", s.llm ? "抽取和回答先用模型，模型出错时改用本机规则。健康、过敏相关的内容默认只在本机处理。"
          : "所有内容都只在这台电脑上处理，不会发到任何地方。", null),
        models.length ? row("模型角色", models.join("；"), null) : null,
        row("配置文件", h("span", {}, "在这个文件里写 ABS_LLM_BASE_URL、ABS_LLM_API_KEY、ABS_LLM_MODEL 三行，改完重新打开应用：",
          h("code", { text: ` ${s.config_file}` })), btn("复制路径", () => copyText(s.config_file)))),
      section("数据",
        row("数据文件夹", h("code", { text: s.data_dir }), btn("复制路径", () => copyText(s.data_dir))),
        row("导出全部数据", "导出成一个 JSON 文件，包含敏感内容，请妥善保管。", btn("导出", busy(exportAll))),
        row("清空全部数据", "删除全部记忆、提醒、原话和 Markdown 文件，不能恢复。建议先导出。", btn("清空…", busy(clearAll), { kind: "danger" }))),
      section("统计与日志",
        row("确认率", `秘书提议 ${stats.proposals} 次，你确认了 ${stats.confirmed} 次。`, h("strong", { text: pct(stats.confirm_rate) })),
        row("提醒", `提醒了 ${stats.reminders_fired} 次，其中说「不用了」的比例`, h("strong", { text: pct(stats.dismiss_rate) })),
        row("未经确认就执行的高风险动作", "必须是 0。", h("strong", { text: String(stats.high_risk_executed_without_confirmation) })),
        audit, h("p", { class: "note", text: "审计日志只记编号和动作，不记内容。" })),
      section("风险策略", h("p", { class: "note", text: "风险等级写在代码里，这里只能看，不能改。" }),
        h("table", { class: "plain" }, h("tbody", {}, Object.entries(s.risk_table).map(([k, v]) =>
          h("tr", {}, h("td", { text: RISK_LABEL[k] || k }), h("td", { text: LEVEL[v] || v })))))),
      section("关于",
        row(`后台秘书 ${s.version || ""}`, "数据都在上面的数据文件夹里，在这台电脑上。", null),
        row("快捷键", "⌘1～⌘8 切换页面，⌘K 回到对话，⌘, 打开设置。输入框里按回车发送，Shift+回车换行。", null))));
  }

  function notifications() {
    if (!("Notification" in window)) return row("系统通知", "这个环境不支持系统通知。提醒仍会出现在应用里。", null);
    const perm = Notification.permission;
    const note = perm === "granted" ? "已开启。窗口在后台时用系统通知提醒你；敏感提醒只显示「有一条敏感提醒」。"
      : perm === "denied" ? "已被拒绝。要开启，请到系统设置的通知里允许。" : "还没开启。窗口在后台时会收不到提醒。";
    return row("系统通知", note, perm === "default" ? btn("开启通知", async () => {
      await Notification.requestPermission();
      render();
    }) : null);
  }

  async function exportAll() {
    const res = await post("/data/export");
    const failed = actionError(res);
    if (failed) throw new Error(failed);
    toast(`已导出 ${res.result.memories} 条记忆到：\n${res.result.path}\n文件包含敏感内容，请妥善保管。`, { sticky: true });
  }

  async function clearAll() {
    const typed = "确认清空所有数据";
    const ok = await confirmDialog({ title: "清空全部数据？", confirmLabel: "清空", danger: true, typed,
      body: "会删除全部记忆、提醒、原话和 Markdown 文件，不能恢复。配置文件保留，审计日志只留编号和动作。" });
    if (!ok) return;
    const req = await post("/data/clear");
    const done = await post(`/action/${req.action_id}/confirm`);
    const failed = actionError(done);
    if (failed) throw new Error(failed);
    toast("已清空全部数据。");
    await changed();
    await render();
  }

  await render();
  return {};
}
