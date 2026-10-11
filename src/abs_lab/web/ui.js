// DOM 小工具。用户内容一律走 textContent；图标用 createElementNS 生成，不用 innerHTML。
export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false || key === "value") continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key in el && typeof value !== "string") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  add(el, children);
  // value 最后设：<select> 要等选项加进去，<textarea> 只认属性不认 value 特性。
  if (props && props.value !== undefined && props.value !== null) el.value = props.value;
  return el;
}

export const field = (label, control) =>
  h("label", { class: "field" }, h("span", { class: "field-label", text: label }), control);

export function add(el, children) {
  for (const child of [children].flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

// 替换全部子节点。不要直接用 replaceChildren/append 传可能为 null 的值，它们会把 null 写成文字。
export function put(el, ...children) {
  el.replaceChildren();
  return add(el, children);
}

const PATHS = {
  chat: ["M4 5.5h16v10H9l-5 4z"],
  inbox: ["M4 13l2.5-8h11L20 13", "M4 13v6h16v-6h-5l-1.5 2.5h-3L9 13z"],
  bell: ["M6.5 16.5V11a5.5 5.5 0 0 1 11 0v5.5l1.5 1.5H5z", "M10 20.5h4"],
  book: ["M5 4.5h11a3 3 0 0 1 3 3v12H8a3 3 0 0 1-3-3z", "M5 16.5a3 3 0 0 1 3-3h11", "M9 8h6"],
  people: ["M12 11.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7z", "M5 20c.8-3.6 3.5-5.5 7-5.5s6.2 1.9 7 5.5"],
  tasks: ["M10 6.5h10", "M10 12h10", "M10 17.5h10", "M4 6.5l1.5 1.5L8 5.5", "M4 12l1.5 1.5L8 11", "M4 17.5l1.5 1.5L8 16.5"],
  profile: ["M4.5 4.5h15v15h-15z", "M12 10.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z", "M8 16c.6-2 2-3 4-3s3.4 1 4 3"],
  plug: ["M9 3.5v4.5", "M15 3.5v4.5", "M7 8h10v3a5 5 0 0 1-10 0z", "M12 16v4.5"],
  settings: ["M4 7h9", "M17 7h3", "M4 17h3", "M11 17h9", "M15 4.5v5", "M9 14.5v5"],
  close: ["M6 6l12 12", "M18 6L6 18"],
  copy: ["M8.5 8.5h11v11h-11z", "M15.5 8.5V4.5h-11v11h4"],
  dot: ["M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10z"],
  diamond: ["M12 4.5l7.5 7.5-7.5 7.5L4.5 12z"],
  triangle: ["M12 4.5l8.5 15h-17z"],
  blocked: ["M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16z", "M6.5 6.5l11 11"],
};

export function icon(name, label) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  if (label) { svg.setAttribute("role", "img"); svg.setAttribute("aria-label", label); }
  else svg.setAttribute("aria-hidden", "true");
  for (const d of PATHS[name] || []) {
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

export function btn(label, onclick, { kind = "", title, disabled, iconName, type = "button" } = {}) {
  return h("button", { type, class: `btn ${kind ? "btn-" + kind : ""}`, onclick, title, disabled },
    iconName ? icon(iconName) : null, label);
}

// 一组按钮里点了一个：处理期间全部禁用，避免重复提交；失败时提示原因。
// 处理完再恢复（成功后按钮通常已经被结果替换掉，恢复的是已经不在页面上的按钮）。
export function busy(fn) {
  return async (event) => {
    const group = event.currentTarget.closest(".row-actions") || event.currentTarget.parentElement;
    const buttons = [...group.querySelectorAll("button")];
    buttons.forEach((b) => { b.disabled = true; });
    try {
      await fn(event);
    } catch (error) {
      toast(error.message || "没有完成。", { tone: "error" });
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
    }
  };
}

export function seal({ size = "", stamp = false } = {}) {
  const el = h("span", { class: `seal ${size} ${stamp ? "stamp" : ""}`, "aria-hidden": "true" }, "记");
  // 盖章只在点「记下」那一刻出现一次；之后回到对话页，节点重新挂上也不再重放。
  if (stamp) el.addEventListener("animationend", () => el.classList.remove("stamp"), { once: true });
  return el;
}

export function riskTag(risk) {
  const shape = { low: "dot", medium: "diamond", high: "triangle", critical: "blocked" }[risk] || "dot";
  const text = { low: "低风险", medium: "中风险", high: "高风险", critical: "已禁用" }[risk] || risk;
  return h("span", { class: `tag tag-${risk}` }, icon(shape), text);
}

export const tag = (text, kind = "") => h("span", { class: `tag ${kind ? "tag-" + kind : ""}` }, text);

export function empty(title, text, examples = [], onPick) {
  return h("div", { class: "empty" }, h("h2", { text: title }), text ? h("p", { text }) : null,
    examples.length ? h("div", { class: "chips" },
      examples.map((ex) => h("button", { type: "button", class: "chip", onclick: () => onPick?.(ex) }, ex))) : null);
}

export function pageHead(title, ...extra) {
  return h("header", { class: "page-head" }, h("h1", { tabindex: "-1", text: title }), ...extra);
}

export function facts(pairs, inline = false) {
  const list = h("dl", { class: `facts ${inline ? "inline" : ""}` });
  for (const [term, value] of pairs) {
    if (value === null || value === undefined || value === "") continue;
    list.append(h("div", {}, h("dt", { text: term }), h("dd", {}, value)));
  }
  return list;
}

export function toast(text, { tone = "", actions = [], sticky = false } = {}) {
  const region = document.getElementById("toasts");
  const close = () => item.remove();
  const item = h("div", { class: `toast ${tone}`, role: tone === "error" ? "alert" : null },
    h("div", { class: "toast-head" }, h("div", { class: "toast-text", text }),
      h("button", { type: "button", class: "btn btn-quiet", "aria-label": "关闭", onclick: close }, icon("close"))),
    actions.length ? h("div", { class: "row-actions" }, actions.map(([label, fn, kind]) =>
      btn(label, busy(async () => { await fn(); close(); }), { kind }))) : null);
  region.append(item);
  if (!sticky && !actions.length) setTimeout(close, 6000);
  return close;
}

export async function copyText(text, done = "已复制。") {
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch {
    toast(text, { sticky: true });  // 剪贴板不可用时，把内容显示出来让人手动复制
  }
}

export function enable(scope) {
  scope.querySelectorAll("button").forEach((b) => { b.disabled = false; });
}
