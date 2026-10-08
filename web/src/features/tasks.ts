import { api } from "../api/client";
import type { Task } from "../api/types.gen";

const labels: Record<Task["status"], string> = {
  planning: "规划中", awaiting_approval: "等待确认", running: "执行中",
  verifying: "校验中", done: "已完成", failed: "失败", cancelled: "已取消",
};

export async function renderTasks(root: HTMLElement): Promise<void> {
  const data = await api.tasks();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "任务面板";
  root.append(heading);
  for (const task of data.items) root.append(renderTask(task));
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.textContent = "还没有任务。";
    root.append(empty);
  }
}

function renderTask(task: Task): HTMLElement {
  const card = document.createElement("article");
  card.className = "task-card";
  const title = document.createElement("h3");
  title.textContent = `${task.complexity} · ${labels[task.status]} · ${task.request}`;
  card.append(title);
  if (task.plan) {
    const plan = document.createElement("p");
    plan.textContent = `计划：${task.plan.subtasks.length} 个子任务，风险上限 ${task.plan.risk_ceiling}`;
    card.append(plan);
    const list = document.createElement("ul");
    for (const subtask of task.plan.subtasks) {
      const item = document.createElement("li");
      item.textContent = `${subtask.status} · ${subtask.goal} · 工具：${subtask.tools.join(", ") || "无"}`;
      list.append(item);
    }
    card.append(list);
  }
  if (["planning", "awaiting_approval", "running", "verifying"].includes(task.status)) {
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "取消任务";
    cancel.onclick = async () => { await api.cancelTask(task.id); const parent = card.parentElement; if (parent) await renderTasks(parent); };
    card.append(cancel);
  }
  if (task.status === "failed") {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = "重试";
    retry.onclick = async () => { await api.retryTask(task.id); const parent = card.parentElement; if (parent) await renderTasks(parent); };
    card.append(retry);
  }
  return card;
}
