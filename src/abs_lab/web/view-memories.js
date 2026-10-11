// 记忆：左边是全部记下的事，右边是一页文档。地址 #/memories/<id> 可以直接打开某一条。
import { CATEGORY, KIND, STATUS, concealed, titleOf, when } from "./format.js";
import { renderDoc } from "./memory-doc.js";
import { loadMemories, on, prefill, state } from "./store.js";
import { copyText, empty, h, icon, pageHead } from "./ui.js";

const KINDS = [["all", "全部"], ["commitment", "承诺"], ["preference", "偏好"], ["fact", "事实"]];
const STATUSES = [["current", "正在记的"], ["pending_confirm", "等你确认"], ["paused", "已暂停"], ["done", "已完成"], ["dismissed", "已取消"], ["any", "全部状态"]];
let filter = { kind: "all", status: "current", q: "" };

export async function mount(root, param) {
  let selected = param;
  const count = h("span", { class: "sub" });
  const list = h("div", { class: "list-scroll" });
  const detail = h("div", { class: "detail-pane" });
  const search = h("input", { class: "input", type: "search", placeholder: "搜索标题、原话、人物", "aria-label": "搜索记忆", value: filter.q });
  const kinds = h("div", { class: "seg", role: "radiogroup", "aria-label": "类型" }, KINDS.map(([value, label]) =>
    h("label", {}, h("input", { type: "radio", name: "mem-kind", value, checked: filter.kind === value }), h("span", { text: label }))));
  const status = h("select", { class: "select compact", "aria-label": "状态", value: filter.status },
    STATUSES.map(([value, label]) => h("option", { value, text: label })));
  root.append(pageHead("记忆", count), h("div", { class: "split" },
    h("section", { class: "list-pane", "aria-label": "记忆列表" },
      h("div", { class: "list-tools" }, search, h("div", { class: "tools-row" }, kinds, status)), list),
    detail));

  const matches = (m) => {
    if (filter.kind !== "all" && m.kind !== filter.kind) return false;
    if (filter.status === "current" && !["active", "pending_confirm", "paused"].includes(m.status)) return false;
    if (!["current", "any"].includes(filter.status) && m.status !== filter.status) return false;
    if (!filter.q) return true;
    if (concealed(m)) return false;  // 隐藏的内容不参与搜索，免得从结果里看出来
    return [m.title, m.content, m.counterpart, m.source_text].some((v) => (v || "").includes(filter.q));
  };

  function renderList() {
    const all = [...state.memories.values()];
    const shown = all.filter(matches).sort((a, b) => (b.confirmed_at || b.created_at).localeCompare(a.confirmed_at || a.created_at));
    count.textContent = all.length ? `共 ${all.length} 条` : "";
    if (!shown.length) {
      list.replaceChildren(filter.q ? h("p", { class: "empty muted", text: `没有和「${filter.q}」有关的记忆。` })
        : empty("还没有记下的事", "在对话里说一件事，点「记下」之后就会出现在这里。", ["我答应小王周五前把报告发给他", "记住：我喜欢喝美式，不加糖"], prefill));
      return;
    }
    const groups = filter.kind === "all" ? Object.keys(KIND) : [filter.kind];
    list.replaceChildren(...groups.flatMap((kind) => {
      const rows = shown.filter((m) => m.kind === kind);
      if (!rows.length) return [];
      return [filter.kind === "all" ? h("p", { class: "section-label", text: `${KIND[kind]} ${rows.length}` }) : null, ...rows.map(row)];
    }).filter(Boolean));
  }

  const row = (m) => h("a", { class: "row", href: `#/memories/${m.id}`, "aria-current": m.id === selected ? "true" : null },
    h("span", { class: "row-title", text: titleOf(m) }),
    h("span", { class: "row-sub" }, h("span", { text: CATEGORY[m.category] || m.category }),
      m.due_at && !concealed(m) ? h("span", { text: when(m.due_at, m.due_has_time) }) : null,
      h("span", { class: "grow" }), m.status !== "active" ? h("span", { text: STATUS[m.status] }) : null));

  function renderDetail() {
    const m = selected && state.memories.get(selected);
    if (!m) {
      detail.replaceChildren(h("div", { class: "placeholder" }, h("div", { class: "stack" },
        h("p", { text: selected ? "这条记忆已经不存在了。" : "选一条记忆，在这里查看和修改。" }),
        state.vaultDir ? h("p", { class: "note" }, "确认过的一般记忆也会写成 Markdown 文件：",
          h("button", { type: "button", class: "btn-link", onclick: () => copyText(state.vaultDir, "已复制文件夹路径。") }, icon("copy"), " 复制文件夹路径")) : null)));
      return;
    }
    detail.replaceChildren(renderDoc(m, { onDeleted: () => { location.hash = "#/memories"; } }));
  }

  let timer = 0;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { filter.q = search.value.trim(); renderList(); }, 150); });
  kinds.addEventListener("change", (event) => { filter.kind = event.target.value; renderList(); });
  status.addEventListener("change", () => { filter.status = status.value; renderList(); });

  await loadMemories();
  renderList();
  renderDetail();
  const off = on("data", () => { renderList(); renderDetail(); });
  return {
    update(next) { selected = next; renderList(); renderDetail(); detail.scrollTop = 0; },
    unmount: off,
  };
}
