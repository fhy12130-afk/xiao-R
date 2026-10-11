// 公共工具：请求、元素、格式化。所有用户内容都用 textContent 插入，不用 innerHTML。
export const CAT = { i_promised: "答应别人的事", entrusted: "别人托付的事", appointment: "约定", todo: "待办",
  reminder: "提醒", allergy: "过敏/禁忌", diet: "饮食偏好", like: "喜欢", dislike: "不喜欢", habit: "习惯",
  communication: "沟通偏好", person_date: "重要日子", note: "备忘", person_pref: "别人的偏好", person_info: "人物信息" };
export const REC = { daily: "每天", weekdays: "每个工作日", weekly: "每周", monthly: "每月", yearly: "每年" };
const STATUS = { active: "", paused: "已暂停", done: "已完成", dismissed: "已取消", pending_confirm: "待确认" };
const HEADERS = { "Content-Type": "application/json", "X-ABS-Client": "web" };
export const API_ORIGIN = globalThis.__ABS_API_ORIGIN__ || "";
export const $ = (s) => document.querySelector(s);

export async function api(path, opts = {}) {
  const res = await fetch(API_ORIGIN + "/api/v1" + path, { ...opts, headers: HEADERS });
  const body = await res.json();
  if (!body.ok) throw new Error(body.error?.message || "请求失败");
  return body.data;
}

export function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "onclick") e.addEventListener("click", v);
    else if (k === "onsubmit") e.addEventListener("submit", v);
    else if (k === "class") e.className = v;
    else if (v !== false && v !== null && v !== undefined) e.setAttribute(k, v === true ? "" : v);
  }
  kids.flat().forEach((k) => k !== null && k !== undefined && k !== false && e.append(k));
  return e;
}

export const btn = (label, fn, cls = "") => el("button", { type: "button", class: cls, onclick: fn }, label);

export function fmt(iso, withTime = true) {
  const opts = { month: "numeric", day: "numeric", weekday: "short" };
  if (withTime) Object.assign(opts, { hour: "2-digit", minute: "2-digit" });
  return new Date(iso).toLocaleString("zh-CN", opts);
}

export function meta(m) {
  const parts = [CAT[m.category] || m.category];
  if (m.counterpart) parts.push("涉及 " + m.counterpart);
  if (m.due_at) parts.push((m.recurrence ? REC[m.recurrence] + "，下一次 " : "") + fmt(m.due_at, m.due_has_time));
  parts.push(m.sensitivity === "sensitive" ? "敏感" : "一般");
  if (STATUS[m.status]) parts.push(STATUS[m.status]);
  if (m.kind === "commitment" && m.status === "active" && m.due_at && !m.recurrence && new Date(m.due_at) < new Date())
    parts.push("已过期");
  return parts.join(" · ");
}
