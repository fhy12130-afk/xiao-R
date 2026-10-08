import { api } from "./api/client";
import { renderInbox } from "./features/approvals";
import { renderTasks } from "./features/tasks";
import { renderProfile } from "./features/profile";
import { notifyReminder, requestNotificationPermission } from "./notifications";

/** M2 主动对话最小壳：聊天与统一收件箱共享同一 API 缓存入口。 */
export function mountM2App(root: HTMLElement): void {
  const nav = document.createElement("nav");
  for (const label of ["对话", "任务", "收件箱", "记忆", "人物", "画像", "提醒", "设置"]) {
    const item = document.createElement("button");
    item.type = "button";
    item.textContent = label;
    item.onclick = () => {
      if (label === "收件箱") void renderInbox(content);
      if (label === "任务") void renderTasks(content);
      if (label === "画像") void renderProfile(content);
    };
    nav.append(item);
  }
  const content = document.createElement("main");
  const form = document.createElement("form");
  const input = document.createElement("input");
  input.placeholder = "告诉秘书要记住的事";
  const send = document.createElement("button");
  send.type = "submit";
  send.textContent = "发送";
  const log = document.createElement("section");
  form.append(input, send);
  form.onsubmit = async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    const user = document.createElement("p");
    user.textContent = `你：${text}`;
    log.append(user);
    await api.messageStream(text, (turn) => {
      const reply = document.createElement("p");
      reply.textContent = `秘书：${turn.reply}`;
      log.append(reply);
      for (const reminder of turn.reminders) window.dispatchEvent(new CustomEvent("abs:reminder", { detail: reminder }));
    });
    await renderInbox(content);
  };
  content.append(log, form);
  root.replaceChildren(nav, content);
  void requestNotificationPermission();
  window.addEventListener("abs:reminder", (event) => {
    notifyReminder((event as CustomEvent).detail as { text?: string; sensitive?: boolean });
  });
}
