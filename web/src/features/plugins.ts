import { api, type PluginRecord } from "../api/client";

/** M3 plugin center: explicit install, review of manifest permissions, and revoke. */
export async function renderPlugins(root: HTMLElement): Promise<void> {
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = "插件中心";
  root.append(heading);
  const note = document.createElement("p");
  note.textContent = "路径在运行 Core 的本机上解析。安装后先检查清单权限，再明确授权。";
  root.append(note);

  const form = document.createElement("form");
  const input = document.createElement("input");
  input.type = "text";
  input.placeholder = "plugins/obsidian_folder";
  input.setAttribute("aria-label", "插件目录");
  const install = document.createElement("button");
  install.type = "submit";
  install.textContent = "安装插件";
  form.append(input, install);
  const list = document.createElement("section");
  form.onsubmit = async (event) => {
    event.preventDefault();
    const path = input.value.trim();
    if (!path) return;
    await api.installPlugin(path);
    await renderPlugins(root);
  };
  root.append(form, list);

  const data = await api.plugins();
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.textContent = "还没有安装插件。";
    list.append(empty);
    return;
  }
  for (const plugin of data.items) list.append(renderPlugin(plugin, root));
}

function renderPlugin(plugin: PluginRecord, parent: HTMLElement): HTMLElement {
  const card = document.createElement("article");
  card.className = "plugin-card";
  const title = document.createElement("h3");
  title.textContent = `${plugin.name} · ${plugin.version}`;
  const meta = document.createElement("p");
  meta.textContent = `${plugin.id} · ${plugin.kind.join(" / ")} · ${plugin.health.status} · ${plugin.authorized ? "已授权" : "未授权"}`;
  const digest = document.createElement("small");
  digest.textContent = `清单摘要：${plugin.digest}`;
  card.append(title, meta, digest);
  const permissions = document.createElement("p");
  const declared = Object.entries(plugin.permissions).flatMap(([area, values]) => values.map((value) => `${area}.${value}`));
  permissions.textContent = declared.length ? `清单声明的权限：${declared.join("、")}` : "清单未声明额外权限。";
  card.append(permissions);

  const actions = document.createElement("div");
  const grant = document.createElement("button");
  grant.type = "button";
  grant.textContent = plugin.authorized ? "已授权" : "授权清单权限";
  grant.disabled = plugin.authorized;
  grant.onclick = async () => {
    if (plugin.authorized || !window.confirm(`确认授权插件「${plugin.name}」声明的全部权限？`)) return;
    await api.grantPlugin(plugin.id, plugin.permissions);
    await renderPlugins(parent);
  };
  const disable = document.createElement("button");
  disable.type = "button";
  disable.textContent = "停用并撤销授权";
  disable.onclick = async () => {
    if (!window.confirm(`停用插件「${plugin.name}」并撤销授权？`)) return;
    await api.disablePlugin(plugin.id);
    await renderPlugins(parent);
  };
  actions.append(grant, disable);
  card.append(actions);
  return card;
}

