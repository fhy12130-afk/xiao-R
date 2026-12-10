// 入口：等 Core 就绪 → 侧栏 → 路由 → 轮询提醒和待处理数量 → 快捷键。
import { get } from "./api.js";
import { deliver, requestNotificationPermission } from "./delivery.js";
import { changed, emit, loadCounts, loadHealth, loadMemories, loadSettings, on, state } from "./store.js";
import { add, btn, h, icon, seal } from "./ui.js";
import * as chat from "./view-chat.js";
import * as inbox from "./view-inbox.js";
import * as reminders from "./view-reminders.js";
import * as memories from "./view-memories.js";
import * as people from "./view-people.js";
import * as tasks from "./view-tasks.js";
import * as profile from "./view-profile.js";
import * as plugins from "./view-plugins.js";
import * as settings from "./view-settings.js";

const ROUTES = [
  { key: "chat", label: "对话", icon: "chat", view: chat },
  { key: "inbox", label: "收件箱", icon: "inbox", view: inbox, count: "inbox" },
  { key: "reminders", label: "提醒", icon: "bell", view: reminders, count: "reminders" },
  { key: "memories", label: "记忆", icon: "book", view: memories },
  { key: "people", label: "人物", icon: "people", view: people },
  { key: "tasks", label: "任务", icon: "tasks", view: tasks, group: 2 },
  { key: "profile", label: "画像", icon: "profile", view: profile, group: 2 },
  { key: "plugins", label: "插件", icon: "plug", view: plugins, group: 2 },
  { key: "settings", label: "设置", icon: "settings", view: settings, group: 3 },
];
const POLL_MS = 15000;
const viewRoot = () => document.getElementById("view");
let current = { key: "", handle: null }, seq = 0;

function parseHash() {
  const [key = "chat", ...rest] = location.hash.replace(/^#\/?/, "").split("/");
  const route = ROUTES.find((r) => r.key === key) || ROUTES[0];
  return { route, param: rest.map(decodeURIComponent).join("/") || "" };
}

function link(route) {
  const n = ROUTES.indexOf(route) + 1;
  return h("a", { href: `#/${route.key}`, dataset: { route: route.key, label: route.label },
    title: n <= 8 ? `${route.label}（⌘${n}）` : `${route.label}（⌘,）`, "aria-keyshortcuts": n <= 8 ? `Meta+${n}` : "Meta+," },
  icon(route.icon), h("span", { text: route.label }),
  route.count ? h("span", { class: "count", dataset: { count: route.count } }) : null);
}

function sidebar() {
  const side = document.getElementById("side");
  side.replaceChildren(
    h("div", { class: "brand" }, seal({ size: "sm" }), h("span", { class: "brand-name", text: "后台秘书" })),
    h("nav", { class: "nav", "aria-label": "主要" }, ROUTES.filter((r) => !r.group).map(link)),
    h("nav", { class: "nav", "aria-label": "更多" }, ROUTES.filter((r) => r.group === 2).map(link)),
    h("div", { class: "side-foot" }, h("nav", { class: "nav", "aria-label": "设置" }, ROUTES.filter((r) => r.group === 3).map(link)),
      h("div", { class: "side-status", id: "status" })));
  updateCounts();
  updateStatus();
}

function updateCounts() {
  for (const badge of document.querySelectorAll("[data-count]")) {
    const n = state.counts[badge.dataset.count] || 0;
    badge.textContent = n ? String(n) : "";
    const a = badge.closest("a");
    a.setAttribute("aria-label", n ? `${a.dataset.label}，${n} 件待处理` : a.dataset.label);
  }
}

function updateStatus() {
  const el = document.getElementById("status");
  if (!el) return;
  const text = !state.online ? "没连上秘书" : state.settings?.llm ? "已连接模型" : "本机规则模式";
  el.replaceChildren(h("span", { class: `dot ${state.online ? "" : "off"}` }), h("span", { text }));
}

export function setOnline(online) {
  if (state.online === online) return;
  state.online = online;
  document.getElementById("banner").hidden = online;
  updateStatus();
}

async function navigate() {
  const { route, param } = parseHash();
  for (const a of document.querySelectorAll(".nav a")) {
    if (a.dataset.route === route.key) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (current.key === route.key && current.handle?.update) { current.handle.update(param); return; }
  current.handle?.unmount?.();
  const mine = ++seq, root = h("div", { class: "view" });
  viewRoot().replaceChildren(root);
  current = { key: route.key, handle: null };
  try {
    const handle = await route.view.mount(root, param);
    if (mine !== seq) { handle?.unmount?.(); return; }
    current.handle = handle;
    (handle?.focus || (() => root.querySelector("h1")?.focus({ preventScroll: true })))();
  } catch (error) {
    if (mine !== seq) return;
    root.replaceChildren(h("div", { class: "page-body" }, h("div", { class: "empty" },
      h("h2", { text: "这一页没能打开" }), h("p", { text: error.message || "" }), btn("重试", navigate, { kind: "primary" }))));
  }
}

async function poll() {
  try {
    const { items } = await get("/surface");
    setOnline(true);
    items.forEach((item) => deliver(item, current.key === "chat"));
    if (items.length) await changed(); else await loadCounts();
  } catch { setOnline(false); }
}

async function waitForCore() {
  const text = document.getElementById("boot-text");
  for (let i = 0; i < 60; i++) {
    try {
      if (globalThis.__ABS_DESKTOP__) {
        const res = await fetch(globalThis.__ABS_API_ORIGIN__ + "/api/health", {
          credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(1500),
        });
        const health = res.ok && await res.json();
        if (health.service !== "abs-lab-core" || health.status !== "ok") return false;
      }
      await loadSettings();
      return true;
    } catch { /* Core 还在启动 */ }
    if (i === 6) text.textContent = "第一次启动会慢一些，正在准备本机数据……";
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

function bootFailed() {
  const box = document.querySelector(".boot-inner");
  box.replaceChildren(seal({ size: "lg" }), h("p", { class: "boot-title", text: "没连上秘书" }),
    add(h("p", { class: "boot-detail" }), ["后台服务没有启动。桌面版请退出后重新打开；日志在 ",
      h("code", { text: "~/Library/Logs/com.abs-lab.desktop/core.log" }), "。网页版请先在终端运行 ",
      h("code", { text: "python run.py serve" }), "。"]),
    btn("重试", () => location.reload(), { kind: "primary" }));
}

function shortcuts(event) {
  if (!(event.metaKey || event.ctrlKey) || event.altKey) return;
  const n = Number(event.key);
  if (n >= 1 && n <= 8) { event.preventDefault(); location.hash = `#/${ROUTES[n - 1].key}`; }
  else if (event.key === ",") { event.preventDefault(); location.hash = "#/settings"; }
  else if (event.key.toLowerCase() === "k") {
    event.preventDefault();
    if (current.key === "chat") chat.focusComposer(); else location.hash = "#/chat";
  }
}

async function start() {
  if (!(await waitForCore())) { bootFailed(); return; }
  sidebar();
  on("counts", updateCounts);
  on("settings", updateStatus);
  window.addEventListener("hashchange", navigate);
  document.addEventListener("keydown", shortcuts);
  await Promise.allSettled([loadMemories(), loadCounts(), loadHealth()]);
  await navigate();
  document.getElementById("boot").remove();
  poll();
  setInterval(poll, POLL_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  if (globalThis.__ABS_DESKTOP__) {
    requestNotificationPermission().catch(() => {});
  }
  emit("ready");
}

start();
