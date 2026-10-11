// 全局状态：设置、健康状态、待处理数量、记忆缓存。页面通过 on/emit 订阅变化。
import { get } from "./api.js";

export const state = {
  settings: null,
  health: null,
  counts: { inbox: 0, reminders: 0 },
  memories: new Map(),
  vaultDir: "",
  online: true,
  prefill: "",
};

const listeners = new Map();
export function on(name, fn) {
  if (!listeners.has(name)) listeners.set(name, new Set());
  listeners.get(name).add(fn);
  return () => listeners.get(name).delete(fn);
}
export function emit(name, detail) {
  for (const fn of listeners.get(name) || []) {
    try { fn(detail); } catch (error) { console.error(error); }
  }
}

export async function loadSettings() {
  state.settings = await get("/settings");
  emit("settings", state.settings);
  return state.settings;
}

export async function loadHealth() {
  state.health = await get("/health");
  return state.health;
}

export async function loadMemories() {
  const data = await get("/memories?status=pending_confirm,active,paused,done,dismissed");
  state.memories = new Map(data.items.map((m) => [m.id, m]));
  state.vaultDir = data.vault_dir || "";
  emit("memories", state.memories);
  return [...state.memories.values()];
}

// 同一条画像建议以前会出现很多张一样的卡片：按内容去重，只显示一张。
export function dedupeCards(items) {
  const seen = new Set();
  return items.filter((a) => {
    if (a.kind !== "profile") return true;
    const key = a.detail;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export async function loadCounts() {
  const [inbox, reminders] = await Promise.all([get("/inbox"), get("/reminders")]);
  state.counts = { inbox: dedupeCards(inbox.items).length, reminders: reminders.awaiting_reaction.length };
  emit("counts", state.counts);
  return state.counts;
}

// 任何写操作之后调用：刷新数量和记忆缓存，再通知当前页面重画。
export async function changed() {
  await Promise.allSettled([loadCounts(), loadMemories()]);
  emit("data");
}

export function prefill(text) {
  state.prefill = text;
  location.hash = "#/chat";
  emit("prefill", text);
}
