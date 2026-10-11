import { api, type ReminderRecord } from "../api/client";

export async function renderReminders(root: HTMLElement): Promise<void> {
  const data = await api.reminders();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "提醒";
  root.append(heading);
  const awaiting = document.createElement("section");
  const awaitingTitle = document.createElement("h3");
  awaitingTitle.textContent = "等你处理";
  awaiting.append(awaitingTitle);
  if (!data.awaiting_reaction.length) appendEmpty(awaiting, "没有待处理提醒。");
  for (const reminder of data.awaiting_reaction) awaiting.append(renderFired(reminder, root));
  root.append(awaiting);
  const upcoming = document.createElement("section");
  const upcomingTitle = document.createElement("h3");
  upcomingTitle.textContent = "已安排";
  upcoming.append(upcomingTitle);
  if (!data.upcoming.length) appendEmpty(upcoming, "没有已安排的提醒。");
  for (const reminder of data.upcoming) {
    const item = document.createElement("article");
    item.className = "reminder-card";
    const when = new Date(reminder.fire_at).toLocaleString();
    item.textContent = `${when} · ${reminder.reason}`;
    upcoming.append(item);
  }
  root.append(upcoming);
}

function renderFired(reminder: ReminderRecord, root: HTMLElement): HTMLElement {
  const item = document.createElement("article");
  item.className = "reminder-card";
  const text = document.createElement("p");
  text.textContent = reminder.reason;
  const actions = document.createElement("div");
  const done = button("完成", async () => { await api.memoryFeedback(reminder.memory_id, "done"); await renderReminders(root); });
  const snooze = button("稍后 1 小时", async () => { await api.memoryFeedback(reminder.memory_id, "snooze", 60); await renderReminders(root); });
  const dismiss = button("不用了", async () => { await api.memoryFeedback(reminder.memory_id, "dismiss"); await renderReminders(root); });
  actions.append(done, snooze, dismiss);
  item.append(text, actions);
  return item;
}

function button(label: string, onClick: () => Promise<void>): HTMLButtonElement {
  const item = document.createElement("button");
  item.type = "button";
  item.textContent = label;
  item.onclick = () => { void onClick(); };
  return item;
}

function appendEmpty(root: HTMLElement, text: string): void {
  const empty = document.createElement("p");
  empty.textContent = text;
  root.append(empty);
}
