// 文字和时间格式。标签和服务端的 patterns.py 保持一致（服务端没有提供标签接口）。
import { state } from "./store.js";

export const CATEGORY = {
  i_promised: "答应别人的事", entrusted: "别人托付的事", appointment: "约定", todo: "待办", reminder: "提醒",
  allergy: "过敏或禁忌", diet: "饮食偏好", like: "喜欢", dislike: "不喜欢", habit: "习惯", communication: "沟通偏好",
  person_date: "重要日子", note: "备忘", person_pref: "别人的偏好", person_info: "人物信息",
};
export const KIND = { commitment: "承诺", preference: "偏好", fact: "事实" };
export const RECURRENCE = { daily: "每天", weekdays: "每个工作日", weekly: "每周", monthly: "每月", yearly: "每年" };
export const STATUS = { pending_confirm: "等你确认", active: "已记下", paused: "已暂停", done: "已完成", dismissed: "已取消" };
export const RISK = { low: "低风险", medium: "中风险", high: "高风险", critical: "已禁用" };
export const PROACTIVITY = {
  quiet: ["安静", "只回答你问的事"],
  standard: ["标准", "重要的事会提醒，安排事情时顺带提起"],
  active: ["积极", "再加每天早上的简报"],
};
export const TASK_STATUS = {
  planning: "需要补充信息", awaiting_approval: "等你批准", running: "执行中", verifying: "核对中",
  done: "已完成", failed: "失败", cancelled: "已取消",
};
export const COMPLEXITY = { S0: "直接回答", S1: "一步", S2: "多步", S3: "分支", clarify: "需要补充" };
export const DOMAIN = {
  schedule: "日程", reminder: "提醒", communication: "沟通", food: "饮食", travel: "出行", work: "工作",
  people: "人", device: "设备", shopping: "购物", other: "其他",
};
const WEEK = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

const tz = () => state.settings?.tz || "Asia/Shanghai";

// Core 返回的时间格式不一：带 Z 的秒级、带微秒和时区的。统一成 Date。
export function toDate(iso) {
  if (!iso) return null;
  const d = new Date(String(iso).replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(d.getTime()) ? null : d;
}

function parts(date) {
  const out = {};
  for (const p of new Intl.DateTimeFormat("en-CA", {
    timeZone: tz(), year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
    hourCycle: "h23", weekday: "short",
  }).formatToParts(date)) out[p.type] = p.value;
  const days = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
  return { y: +out.year, m: +out.month, d: +out.day, hm: `${out.hour}:${out.minute}`, wd: days[out.weekday] };
}

const dayNumber = (p) => Date.UTC(p.y, p.m - 1, p.d) / 864e5;

// 「今天」「明天」「周五」「10月16日 周五」
export function dayLabel(iso) {
  const date = toDate(iso);
  if (!date) return "";
  const p = parts(date), now = parts(new Date());
  const diff = dayNumber(p) - dayNumber(now);
  if (diff === 0) return "今天";
  if (diff === 1) return "明天";
  if (diff === 2) return "后天";
  if (diff === -1) return "昨天";
  if (diff > 2 && diff < 7) return WEEK[p.wd];
  return `${p.y !== now.y ? p.y + "年" : ""}${p.m}月${p.d}日 ${WEEK[p.wd]}`;
}

export function timeLabel(iso) {
  const date = toDate(iso);
  return date ? parts(date).hm : "";
}

export function when(iso, withTime = true) {
  const day = dayLabel(iso);
  return withTime && day ? `${day} ${timeLabel(iso)}` : day;
}

export function todayLine() {
  const p = parts(new Date());
  return `${p.m}月${p.d}日 ${WEEK[p.wd]}`;
}

export function dayKey(iso) {
  const date = toDate(iso);
  return date ? dayNumber(parts(date)) - dayNumber(parts(new Date())) : null;
}

// 私密通道关闭时，敏感记忆的内容一律不显示。
export const concealed = (m) => m && m.sensitivity === "sensitive" && state.settings && !state.settings.channel_private;
export const titleOf = (m) => (concealed(m) ? "敏感内容，已隐藏" : m?.title || "");

export function isOverdue(m) {
  const due = toDate(m.due_at);
  return m.kind === "commitment" && m.status === "active" && !m.recurrence && due && due < new Date();
}

const FOLDER = { commitment: "承诺", preference: "偏好", fact: "事实" };
export function vaultPath(m) {
  if (!state.vaultDir || !m) return "";
  return `${state.vaultDir}/${FOLDER[m.kind] || m.kind}/${String(m.handle).padStart(4, "0")}-${m.id}.md`;
}

export const personaName = (id) => state.settings?.persona_names?.[id] || id;
