import { api, type MemoryRecord } from "../api/client";

const statusLabel: Record<string, string> = {
  active: "生效", paused: "已暂停", pending_confirm: "待确认", done: "已完成", dismissed: "已忽略",
};

/** M2 memory view: search and low-risk pause/sensitivity edits stay on the same API contract as the legacy UI. */
export async function renderMemories(root: HTMLElement): Promise<void> {
  const form = document.createElement("form");
  form.setAttribute("role", "search");
  const input = document.createElement("input");
  input.type = "search";
  input.placeholder = "搜索标题、原话或人物";
  input.setAttribute("aria-label", "搜索记忆");
  const button = document.createElement("button");
  button.type = "submit";
  button.textContent = "搜索";
  form.append(input, button);
  const list = document.createElement("section");
  const render = async (query = "") => {
    const data = await api.memories("active,paused,pending_confirm", query);
    list.replaceChildren();
    if (!data.items.length) {
      const empty = document.createElement("p");
      empty.textContent = query ? `没有找到“${query}”相关记忆。` : "还没有记忆。对话中说“记住……”即可开始。";
      list.append(empty);
      return;
    }
    for (const memory of data.items) list.append(renderMemory(memory, list, render, data.vault_dir));
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    await render(input.value.trim());
  };
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "记忆";
  root.append(heading, form, list);
  await render();
}

function renderMemory(memory: MemoryRecord, parent: HTMLElement, refresh: (query?: string) => Promise<void>, vaultDir: string): HTMLElement {
  const card = document.createElement("article");
  card.className = "memory-card";
  const title = document.createElement("h3");
  title.textContent = `#${memory.handle} ${memory.title}`;
  const detail = document.createElement("p");
  detail.textContent = `${statusLabel[memory.status] || memory.status} · ${memory.category} · ${memory.sensitivity === "sensitive" ? "敏感" : "一般"}`;
  const content = document.createElement("p");
  content.textContent = memory.content;
  const source = document.createElement("small");
  source.textContent = `来源：${memory.source_text || "主动对话"}`;
  card.append(title, detail, content, source);
  const actions = document.createElement("div");
  actions.className = "actions";
  const pause = document.createElement("button");
  pause.type = "button";
  pause.textContent = memory.status === "paused" ? "恢复" : "暂停";
  pause.onclick = async () => {
    await api.patchMemory(memory.id, { status: memory.status === "paused" ? "active" : "paused" });
    await refresh();
  };
  const sensitivity = document.createElement("button");
  sensitivity.type = "button";
  sensitivity.textContent = memory.sensitivity === "sensitive" ? "标为一般" : "标为敏感";
  sensitivity.onclick = async () => {
    await api.patchMemory(memory.id, { sensitivity: memory.sensitivity === "sensitive" ? "normal" : "sensitive" });
    await refresh();
  };
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "删除";
  remove.onclick = async () => {
    if (!window.confirm(`删除 #${memory.handle}？这会同时处理它的提醒和 Markdown 镜像。`)) return;
    await api.deleteMemory(memory.id, true);
    await refresh();
  };
  actions.append(pause, sensitivity, remove);
  card.append(actions);
  const note = document.createElement("small");
  note.textContent = `Markdown 镜像：${vaultDir}`;
  card.append(note);
  void parent;
  return card;
}
