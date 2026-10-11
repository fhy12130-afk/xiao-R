// 插件：日历、笔记文件夹这类输入。安装后要你逐项看过权限、明确授权才会运行。
import { get, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { changed, on } from "./store.js";
import { btn, busy, empty, field, h, pageHead, tag, toast } from "./ui.js";

const KIND = { source: "输入", capability: "能力", channel: "通道" };
const AREA = { data_read: "读取", data_write: "写入", network: "联网", secrets: "密钥" };
const HEALTH = { running: "运行中", stopped: "未运行", degraded: "部分可用", error: "出错", unauthorized: "未授权" };

const perms = (p) => Object.entries(p.permissions || {}).flatMap(([area, values]) =>
  (Array.isArray(values) ? values : []).map((v) => `${AREA[area] || area}：${v}`));

export async function mount(root) {
  const body = h("div", { class: "page-body" });
  root.append(pageHead("插件"), body);
  const path = h("input", { class: "input", placeholder: "例如 plugins/obsidian_folder，或完整路径" });
  const form = h("form", { class: "task-new", onsubmit: busy(async (event) => {
    event.preventDefault();
    if (!path.value.trim()) return;
    const res = await post("/plugins/install", { path: path.value.trim() });
    path.value = "";
    toast(`已安装「${res.manifest.name || res.manifest.id}」。看过权限后再授权。`);
    await changed();
  }) }, field("插件文件夹", path), btn("安装", null, { kind: "primary", type: "submit" }));

  async function render() {
    const { items } = await get("/plugins");
    body.replaceChildren(h("div", { class: "stack narrow" }, form,
      h("p", { class: "note", text: "路径按运行秘书的这台电脑解析。仓库自带日历（ICS）、Obsidian 笔记文件夹和系统通知三个插件。" }),
      items.length ? items.map(card) : empty("还没有安装插件", "插件只能读写清单里写明的东西，装好后不会自动运行。")));
  }

  function card(p) {
    const list = perms(p);
    const health = p.health || {};
    return h("section", { class: "slip", "aria-label": p.name || p.id },
      h("div", { class: "slip-top" }, (p.kind || []).map((k) => tag(KIND[k] || k)),
        tag(p.authorized ? "已授权" : "未授权", p.authorized ? "low" : ""), h("span", { text: HEALTH[health.status] || health.status || "" })),
      h("p", { class: "slip-title", text: `${p.name || p.id} ${p.version || ""}` }),
      h("div", { class: "plugin-perm" }, h("span", { text: list.length ? "申请的权限" : "没有申请额外权限" }), list.map((x) => h("span", { text: x }))),
      (p.tools || []).length ? h("p", { class: "slip-why", text: `提供的工具：${p.tools.map((t) => t.name).join("、")}` }) : null,
      health.last_error ? h("p", { class: "field-error", text: `最近一次错误：${health.last_error}` }) : null,
      h("div", { class: "slip-foot" }, h("div", { class: "row-actions" },
        p.authorized ? null : btn("授权", busy(() => grant(p, list)), { kind: "primary" }),
        btn("停用并撤销授权", busy(() => disable(p)), { kind: "danger" }))));
  }

  async function grant(p, list) {
    const ok = await confirmDialog({ title: `授权「${p.name || p.id}」？`, confirmLabel: "授权",
      body: (list.length ? `它会获得这些权限：\n${list.join("\n")}` : "它没有申请额外权限。") + "\n\n随时可以停用并撤销。" });
    if (!ok) return;
    await post(`/plugins/${encodeURIComponent(p.id)}/grant`, { granted: p.permissions || {} });
    toast("已授权。");
    await changed();
  }

  async function disable(p) {
    const ok = await confirmDialog({ title: `停用「${p.name || p.id}」？`, confirmLabel: "停用", danger: true,
      body: "停用后不再读取新内容，授权一起撤销。已经记下的内容不受影响。" });
    if (!ok) return;
    await post(`/plugins/${encodeURIComponent(p.id)}/disable`);
    toast("已停用。");
    await changed();
  }

  await render();
  return { unmount: on("data", render) };
}
