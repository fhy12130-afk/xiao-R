import { api } from "../api/client";
import type { ProfileTrait } from "../api/types.gen";

const statusLabel: Record<string, string> = {
  proposed: "待确认", active: "生效", paused: "已暂停", rejected: "已拒绝", review: "待复查",
};

/** Minimal M5 profile page: grouped traits, evidence and the learning switch. */
export async function renderProfile(root: HTMLElement): Promise<void> {
  const data = await api.profiles();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "用户画像";
  root.append(heading);

  const toggle = document.createElement("label");
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.checked = data.learning_paused;
  checkbox.onchange = async () => { await api.learningPause(checkbox.checked); };
  toggle.append(checkbox, document.createTextNode("暂停学习"));
  root.append(toggle);

  const exportButton = document.createElement("button");
  exportButton.type = "button";
  exportButton.textContent = "导出画像";
  exportButton.onclick = async () => {
    const exported = await api.profileExport();
    const blob = new Blob([JSON.stringify(exported, null, 2)], { type: "application/json" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "abs-profile.json";
    link.click();
    URL.revokeObjectURL(link.href);
  };
  root.append(exportButton);

  const groups = new Map<string, ProfileTrait[]>();
  for (const trait of data.items) groups.set(trait.domain, [...(groups.get(trait.domain) || []), trait]);
  for (const [domain, traits] of groups) {
    const section = document.createElement("section");
    const title = document.createElement("h3");
    title.textContent = domain;
    section.append(title);
    for (const trait of traits) section.append(renderTrait(trait, root));
    root.append(section);
  }
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.textContent = "还没有画像条目。";
    root.append(empty);
  }
}

function renderTrait(trait: ProfileTrait, parent: HTMLElement): HTMLElement {
  const card = document.createElement("article");
  card.className = "profile-card";
  const title = document.createElement("h4");
  title.textContent = trait.statement;
  card.append(title);
  const detail = document.createElement("p");
  detail.textContent = `${trait.origin === "explicit" ? "主动提供" : "系统推断"} · ${statusLabel[trait.status] || trait.status} · 置信度 ${(trait.confidence * 100).toFixed(0)}%`;
  card.append(detail);
  const evidence = document.createElement("small");
  evidence.textContent = `依据：${trait.evidence_ids.length ? trait.evidence_ids.join(", ") : "无"}`;
  card.append(evidence);
  if (trait.status === "active") {
    const pause = document.createElement("button");
    pause.type = "button";
    pause.textContent = "暂停这条画像";
    pause.onclick = async () => { await api.pauseProfile(trait.id); await renderProfile(parent); };
    card.append(pause);
  }
  const edit = document.createElement("button");
  edit.type = "button";
  edit.textContent = "编辑";
  edit.onclick = async () => {
    const statement = window.prompt("修改画像描述", trait.statement);
    if (statement && statement.trim() !== trait.statement) {
      await api.updateProfile(trait.id, { statement: statement.trim() });
      await renderProfile(parent);
    }
  };
  card.append(edit);
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "删除";
  remove.onclick = async () => {
    if (window.confirm("删除这条画像？")) {
      await api.deleteProfile(trait.id);
      await renderProfile(parent);
    }
  };
  card.append(remove);
  return card;
}
