import { api } from "../api/client";

export async function renderPeople(root: HTMLElement): Promise<void> {
  const data = await api.people();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "人物";
  root.append(heading);
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.textContent = "还没有人物记忆。说“我答应小王周五交报告”即可建立关联。";
    root.append(empty);
    return;
  }
  for (const group of data.items) {
    const section = document.createElement("section");
    const title = document.createElement("h3");
    title.textContent = `${group.name}（${group.memories.length} 条）`;
    section.append(title);
    const list = document.createElement("ul");
    for (const memory of group.memories) {
      const item = document.createElement("li");
      item.textContent = `#${memory.handle} ${memory.title} · ${memory.content}`;
      list.append(item);
    }
    section.append(list);
    root.append(section);
  }
}
