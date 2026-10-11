// 确认对话框：只用于删除、清空、授权插件、批准高风险计划。
// 没有默认按钮：焦点先落在「取消」（或确认语输入框），按回车不会确认，Esc 关闭。
import { btn, h } from "./ui.js";

let seq = 0;

/**
 * @param {{title: string, body: string, confirmLabel?: string, danger?: boolean, typed?: string}} opts
 *   typed：必须先输入的确认语（清空全部数据）。输入一致前，确认按钮不可用。
 * @returns {Promise<boolean>}
 */
export function confirmDialog({ title, body, confirmLabel = "确认", danger = false, typed = "" }) {
  return new Promise((resolve) => {
    const id = `dialog-${++seq}`;
    const before = document.activeElement;
    const app = document.getElementById("app");
    const input = typed ? h("input", { class: "input", type: "text", autocomplete: "off", spellcheck: "false" }) : null;
    const ok = btn(confirmLabel, () => finish(true), { kind: danger ? "danger-solid" : "primary", disabled: Boolean(typed) });
    const cancel = btn("取消", () => finish(false));
    const panel = h("div", {
      class: "dialog", role: "alertdialog", "aria-modal": "true",
      "aria-labelledby": `${id}-title`, "aria-describedby": `${id}-body`,
    },
    h("h2", { id: `${id}-title`, text: title }),
    h("p", { id: `${id}-body`, text: body }),
    input ? h("label", { class: "field" }, h("span", { class: "field-label", text: `请输入「${typed}」` }), input) : null,
    h("div", { class: "row-actions" }, cancel, ok));
    const backdrop = h("div", { class: "dialog-backdrop" }, panel);

    function finish(value) {
      document.removeEventListener("keydown", onKey, true);
      backdrop.remove();
      if (app) app.inert = false;
      if (before && typeof before.focus === "function") before.focus();
      resolve(value);
    }

    function onKey(event) {
      if (event.key === "Escape") {
        event.preventDefault();
        finish(false);
      } else if (event.key === "Enter" && event.target === input) {
        event.preventDefault();  // 在输入框里按回车不确认，必须明确点按钮
      } else if (event.key === "Tab") {
        const items = [...panel.querySelectorAll("button:not(:disabled), input")];
        const first = items[0];
        const last = items[items.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    }

    if (input) input.addEventListener("input", () => { ok.disabled = input.value.trim() !== typed; });
    backdrop.addEventListener("mousedown", (event) => { if (event.target === backdrop) finish(false); });
    document.addEventListener("keydown", onKey, true);
    document.body.append(backdrop);
    if (app) app.inert = true;
    (input || cancel).focus();
  });
}
