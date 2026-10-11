// 人物：按人整理和别人有关的记忆。
import { get } from "./api.js";
import { CATEGORY, concealed, titleOf, when } from "./format.js";
import { on, prefill } from "./store.js";
import { empty, h, pageHead } from "./ui.js";

export async function mount(root, param) {
  let selected = param, groups = [];
  const list = h("div", { class: "list-scroll" });
  const detail = h("div", { class: "detail-pane" });
  root.append(pageHead("人物"), h("div", { class: "split" },
    h("section", { class: "list-pane", "aria-label": "人物列表" }, list), detail));

  function render() {
    if (!groups.length) {
      list.replaceChildren(empty("还没有和别人有关的记忆", "提到某个人的事记下之后，会按人整理在这里。",
        ["我妈不吃辣", "我答应小王周五前把报告发给他"], prefill));
      detail.replaceChildren();
      return;
    }
    const current = groups.find((g) => g.name === selected) || groups[0];
    list.replaceChildren(...groups.map((g) => h("a", {
      class: "row", href: `#/people/${encodeURIComponent(g.name)}`, "aria-current": g === current ? "true" : null,
    }, h("span", { class: "row-title", text: g.name }), h("span", { class: "row-sub", text: `${g.memories.length} 条记忆` }))));
    detail.replaceChildren(h("article", { class: "doc" },
      h("p", { class: "doc-crumb", text: "人物" }),
      h("div", { class: "doc-head" }, h("h2", { class: "doc-title", text: current.name })),
      h("div", {}, current.memories.map((m) => h("a", { class: "row", href: `#/memories/${m.id}` },
        h("span", { class: "row-title", text: titleOf(m) }),
        h("span", { class: "row-sub" }, h("span", { text: CATEGORY[m.category] || m.category }),
          m.due_at && !concealed(m) ? h("span", { text: when(m.due_at, m.due_has_time) }) : null))))));
  }

  async function load() {
    groups = (await get("/people")).items;
    render();
  }
  await load();
  const off = on("data", load);
  return { update(next) { selected = next; render(); }, unmount: off };
}
