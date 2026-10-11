// 对话：顶部是今天的日期和待处理的事，下面是这次打开以来的对话。切换页面不会清空。
import { get, say } from "./api.js";
import { entry, errorEntry, noteEntry, reminderSlip, turnEntry, userEntry } from "./chat-items.js";
import { titleOf, todayLine, when } from "./format.js";
import { changed, on, state } from "./store.js";
import { add, btn, h, put } from "./ui.js";

const EXAMPLES = ["我答应小王周五前把报告发给他", "我对花生过敏，我妈不吃辣", "每周三下午3点组会", "我答应过小王什么？"];
const log = h("div", { class: "log", role: "log", "aria-live": "polite", "aria-label": "对话记录" });
let mounted = null;
let sending = false;

// 后台送来的东西：到点提醒是便签，Obsidian 同步说明是一行小字，简报是一段话。
export function receive(item) {
  if (item.memory_id) log.append(reminderSlip(item));
  else if (/确认删除 #\d+/.test(item.text)) log.append(deleteAsk(item.text));
  else if (item.text.includes("\n")) log.append(entry("bot", "秘书", h("p", { class: "entry-text", text: item.text })));
  else log.append(noteEntry(item.text));
  mounted?.scroll();
}

// 在 Obsidian 里删掉了文件：秘书先问要不要删除这条记忆。按钮发出的就是聊天命令。
function deleteAsk(text) {
  const handle = text.match(/确认删除 #(\d+)/)[1];
  const actions = h("div", { class: "row-actions" },
    btn("删除这条记忆", () => send(`确认删除 #${handle}`), { kind: "danger" }),
    btn("保留，恢复文件", () => send(`取消删除 #${handle}`)));
  return entry("bot", "秘书", h("p", { class: "entry-text", text }), actions);
}

async function send(text) {
  if (!text || sending) return;
  sending = true;
  mounted?.setBusy(true);
  const mine = userEntry(text);
  log.append(mine);
  mounted?.scroll();
  let thinking = null;
  const timer = setTimeout(() => {
    thinking = entry("thinking", "秘书", h("p", { class: "entry-text", text: "正在想……" }));
    log.append(thinking);
    mounted?.scroll();
  }, 600);
  try {
    const data = await say(text);
    log.append(turnEntry(data));
    (data.reminders || []).forEach(receive);
    changed();
  } catch (error) {
    const failed = errorEntry(`没有发出去：${error.message}`, () => { failed.remove(); mine.remove(); send(text); });
    log.append(failed);
  } finally {
    clearTimeout(timer);
    thinking?.remove();
    sending = false;
    mounted?.setBusy(false);
    mounted?.scroll();
    mounted?.renderHead();
  }
}

export function mount(root) {
  const head = h("header", { class: "day-head" });
  const scroll = h("div", { class: "chat-scroll" },
    h("div", { class: "chat-col" }, h("h1", { class: "sr-only", tabindex: "-1", text: "对话" }), head, log));
  const input = h("textarea", { rows: "1", maxlength: "4000", placeholder: "说一件要记住或要提醒的事", "aria-label": "对秘书说" });
  const sendBtn = btn("发送", null, { kind: "primary", type: "submit" });
  const form = h("form", { class: "composer", onsubmit: (event) => { event.preventDefault(); submit(); } }, input, sendBtn);
  root.append(h("div", { class: "chat" }, scroll, h("div", { class: "composer-wrap" }, form,
    h("p", { class: "composer-hint", text: "回车发送，Shift+回车换行。记下的事都在「记忆」里，可以随时修改或删除。" }))));

  let next = null;
  const autosize = () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 180) + "px"; };
  const fill = (text) => { input.value = text; autosize(); input.focus(); };
  function submit() {
    const text = input.value.trim();
    if (!text || sending) return;
    input.value = "";
    autosize();
    send(text);
  }
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", (event) => {
    // 输入法正在选字时按回车只是上屏，不发送。
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      submit();
    }
  });

  function renderHead() {
    const { inbox, reminders } = state.counts;
    const todo = [];
    if (inbox) todo.push(h("a", { href: "#/inbox", text: `${inbox} 件事等你确认` }));
    if (reminders) todo.push(h("a", { href: "#/reminders", text: `${reminders} 个提醒等你处理` }));
    const line = h("p", { class: "day-line" });
    if (todo.length) add(line, ["有 ", todo[0], todo[1] ? "，" : "", todo[1] || "", "。"]);
    else line.textContent = "今天没有要处理的事。";
    const m = next && state.memories.get(next.memory_id);
    const nextLine = next ? h("p", { class: "day-line", text: `下一个提醒：${when(next.fire_at)} ${m ? titleOf(m) : ""}` }) : null;
    const fresh = !log.childElementCount;
    put(head, h("p", { class: "day-date", text: todayLine() }), line, nextLine,
      fresh ? h("p", { class: "day-line", text: "告诉我要记住的事、答应别人的事或者要提醒的事。我会先写一张便签给你看，你点「记下」才保存。" }) : null,
      fresh ? h("div", { class: "chips" }, EXAMPLES.map((ex) => h("button", { type: "button", class: "chip", onclick: () => fill(ex) }, ex))) : null);
  }
  async function loadNext() {
    try { next = (await get("/reminders")).upcoming[0] || null; } catch { next = null; }
    renderHead();
  }

  mounted = {
    scroll: () => requestAnimationFrame(() => { scroll.scrollTop = scroll.scrollHeight; }),
    setBusy: (value) => { sendBtn.disabled = value; },
    focus: () => input.focus({ preventScroll: true }),
    renderHead,
  };
  if (state.prefill) { fill(state.prefill); state.prefill = ""; }
  const offs = [on("counts", renderHead), on("data", loadNext), on("prefill", (text) => { fill(text); state.prefill = ""; })];
  renderHead();
  loadNext();
  mounted.scroll();
  return { focus: mounted.focus, unmount: () => { offs.forEach((off) => off()); mounted = null; } };
}

export const focusComposer = () => mounted?.focus();
