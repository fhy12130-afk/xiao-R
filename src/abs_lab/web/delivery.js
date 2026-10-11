// 后台送来的东西（到点提醒、Obsidian 同步说明、每日简报）怎么呈现：
// 一律记进对话；不在对话页时右下角弹提示条；窗口在后台时发系统通知。
import { feedback } from "./chat-items.js";
import { state } from "./store.js";
import { toast } from "./ui.js";
import { receive } from "./view-chat.js";

export function deliver(item, onChatPage) {
  receive(item);
  const m = item.memory_id ? state.memories.get(item.memory_id) : null;
  const hidden = item.sensitive && !state.settings?.channel_private;
  if (!onChatPage || document.hidden) {
    if (item.memory_id) {
      const text = hidden ? "到时间了：有一条敏感提醒" : `到时间了：${m?.title || item.body || ""}`;
      toast(text, { actions: [
        ["完成", () => feedback(item.memory_id, "done"), "primary"],
        ["晚点再说", () => feedback(item.memory_id, "snooze")],
      ] });
    } else {
      toast(item.text.split("\n")[0]);
    }
  }
  if (document.hidden || !document.hasFocus()) notify(item, m);
}

// 系统通知可能出现在锁屏上：敏感提醒一律只写「有一条敏感提醒」。
function notify(item, m) {
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  const body = item.sensitive ? "有一条敏感提醒" : item.memory_id ? (m?.title || item.body || "") : item.text.split("\n")[0];
  try {
    new Notification("后台秘书", { body });
  } catch {
    // 有的环境只允许 Service Worker 发通知；提醒仍然显示在应用里。
  }
}
