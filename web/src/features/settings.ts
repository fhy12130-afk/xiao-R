import { api } from "../api/client";

export async function renderSettings(root: HTMLElement): Promise<void> {
  const data = await api.settings();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "设置";
  root.append(heading);
  const status = document.createElement("p");
  status.setAttribute("aria-live", "polite");
  status.textContent = data.llm ? "模型：已连接" : "模型：离线规则模式";
  root.append(status);

  const form = document.createElement("form");
  const proactivity = document.createElement("select");
  proactivity.setAttribute("aria-label", "主动程度");
  for (const [value, label] of [["quiet", "安静"], ["standard", "标准"], ["active", "积极"]]) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    option.selected = value === data.proactivity;
    proactivity.append(option);
  }
  form.append(labelled("主动程度", proactivity));
  const persona = document.createElement("select");
  persona.setAttribute("aria-label", "人格");
  for (const value of data.personas) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    option.selected = value === data.persona;
    persona.append(option);
  }
  form.append(labelled("人格", persona));
  const privateChannel = checkbox("私密通道", data.channel_private);
  const shareSensitive = checkbox("允许云端模型处理敏感内容", data.llm_share_sensitive);
  form.append(privateChannel.label, shareSensitive.label);
  const save = document.createElement("button");
  save.type = "submit";
  save.textContent = "保存设置";
  form.append(save);
  form.onsubmit = async (event) => {
    event.preventDefault();
    const result = await api.updateSettings({
      proactivity: proactivity.value,
      persona: persona.value,
      channel_private: privateChannel.input.checked,
      llm_share_sensitive: shareSensitive.input.checked,
    });
    status.textContent = result.messages.length ? result.messages.join(" ") : "设置已保存。";
  };
  root.append(form);

  const vault = document.createElement("section");
  const vaultTitle = document.createElement("h3");
  vaultTitle.textContent = "Obsidian 与数据";
  const vaultText = document.createElement("p");
  vaultText.textContent = `Markdown 镜像：${data.vault_dir}；数据目录：${data.data_dir}`;
  const sync = document.createElement("button");
  sync.type = "button";
  sync.textContent = "读回 Obsidian 修改";
  sync.onclick = async () => {
    const result = await api.vaultSync();
    status.textContent = result.notes.length ? result.notes.join(" ") : "没有新的修改。";
  };
  const exportButton = document.createElement("button");
  exportButton.type = "button";
  exportButton.textContent = "导出全部数据（JSON）";
  exportButton.onclick = async () => {
    const result = await api.exportData();
    status.textContent = `导出请求已创建${result.path ? `：${String(result.path)}` : "，请按确认流程继续"}。`;
  };
  vault.append(vaultTitle, vaultText, sync, exportButton);
  root.append(vault);
}

function labelled(text: string, input: HTMLInputElement | HTMLSelectElement): HTMLLabelElement {
  const label = document.createElement("label");
  label.append(document.createTextNode(`${text}：`), input);
  return label;
}

function checkbox(text: string, checked: boolean): { label: HTMLLabelElement; input: HTMLInputElement } {
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  const label = labelled(text, input);
  return { label, input };
}
