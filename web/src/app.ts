import { api } from "./api/client";
import { renderInbox } from "./features/approvals";
import { renderMemories } from "./features/memories";
import { renderPeople } from "./features/people";
import { renderProfile } from "./features/profile";
import { renderPlugins } from "./features/plugins";
import { renderReminders } from "./features/reminders";
import { renderSettings } from "./features/settings";
import { renderTasks } from "./features/tasks";
import { notifyReminder, requestNotificationPermission } from "./notifications";

type RouteKey = "conversation" | "tasks" | "inbox" | "memories" | "people" | "profile" | "reminders" | "plugins" | "settings";
type Route = { key: RouteKey; label: string; render: (root: HTMLElement) => void | Promise<void> };

/** M2 active interaction shell. Hash routes keep every contract page deep-linkable without a new dependency. */
export function mountM2App(root: HTMLElement): void {
  const content = document.createElement("main");
  content.id = "m2-content";
  content.setAttribute("tabindex", "-1");
  const log = document.createElement("section");
  log.setAttribute("aria-live", "polite");
  log.setAttribute("aria-label", "对话记录");
  const form = createConversationForm(log, content);
  const routes: Route[] = [
    { key: "conversation", label: "对话", render: (target) => renderConversation(target, log, form) },
    { key: "tasks", label: "任务", render: renderTasks },
    { key: "inbox", label: "收件箱", render: renderInbox },
    { key: "memories", label: "记忆", render: renderMemories },
    { key: "people", label: "人物", render: renderPeople },
    { key: "profile", label: "画像", render: renderProfile },
    { key: "reminders", label: "提醒", render: renderReminders },
    { key: "plugins", label: "插件", render: renderPlugins },
    { key: "settings", label: "设置", render: renderSettings },
  ];
  const nav = document.createElement("nav");
  nav.setAttribute("aria-label", "主导航");
  const buttons = new Map<RouteKey, HTMLButtonElement>();
  for (const route of routes) {
    const item = document.createElement("button");
    item.type = "button";
    item.textContent = route.label;
    item.dataset.route = route.key;
    item.onclick = () => { window.location.hash = route.key; };
    buttons.set(route.key, item);
    nav.append(item);
  }
  root.replaceChildren(nav, content);
  let renderVersion = 0;
  const navigate = async () => {
    const requested = window.location.hash.slice(1) as RouteKey;
    const route = routes.find((item) => item.key === requested) || routes[0];
    if (window.location.hash !== `#${route.key}`) window.history.replaceState(null, "", `#${route.key}`);
    for (const [key, button] of buttons) {
      button.setAttribute("aria-current", key === route.key ? "page" : "false");
      button.setAttribute("aria-pressed", String(key === route.key));
    }
    const version = ++renderVersion;
    try {
      await route.render(content);
      if (version === renderVersion) content.focus({ preventScroll: true });
    } catch (error) {
      if (version !== renderVersion) return;
      renderError(content, error, navigate);
    }
  };
  window.addEventListener("hashchange", () => { void navigate(); });
  window.addEventListener("abs:reminder", (event) => {
    notifyReminder((event as CustomEvent).detail as { text?: string; sensitive?: boolean });
  });
  void requestNotificationPermission();
  void navigate();
}

function renderConversation(root: HTMLElement, log: HTMLElement, form: HTMLFormElement): void {
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "对话";
  const hint = document.createElement("p");
  hint.textContent = "告诉秘书要记住的事、答应别人的事或需要提醒的事。";
  root.append(heading, hint, log, form);
}

function createConversationForm(log: HTMLElement, content: HTMLElement): HTMLFormElement {
  const form = document.createElement("form");
  const input = document.createElement("input");
  input.type = "text";
  input.required = true;
  input.placeholder = "告诉秘书要记住的事";
  input.setAttribute("aria-label", "发送消息");
  const send = document.createElement("button");
  send.type = "submit";
  send.textContent = "发送";
  const status = document.createElement("span");
  status.setAttribute("aria-live", "polite");
  form.append(input, send, status);
  form.onsubmit = async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    const user = document.createElement("p");
    user.textContent = `你：${text}`;
    log.append(user);
    send.disabled = true;
    status.textContent = "处理中…";
    try {
      await api.messageStream(text, (turn) => {
        const reply = document.createElement("p");
        reply.textContent = `秘书：${turn.reply}`;
        log.append(reply);
        for (const reminder of turn.reminders) window.dispatchEvent(new CustomEvent("abs:reminder", { detail: reminder }));
      });
      status.textContent = "已处理";
    } catch (error) {
      const failure = document.createElement("p");
      failure.textContent = `秘书：${error instanceof Error ? error.message : "消息处理失败"}`;
      log.append(failure);
      status.textContent = "发送失败";
    } finally {
      send.disabled = false;
      content.focus({ preventScroll: true });
    }
  };
  return form;
}

function renderError(root: HTMLElement, error: unknown, retry: () => Promise<void>): void {
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "页面暂时不可用";
  const detail = document.createElement("p");
  detail.textContent = error instanceof Error ? error.message : "请求失败，请稍后再试。";
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "重试";
  button.onclick = () => { void retry(); };
  root.append(heading, detail, button);
}
