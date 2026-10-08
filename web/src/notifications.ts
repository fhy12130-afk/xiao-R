/** Browser notification bridge used by the desktop shell and ordinary web UI. */
export async function requestNotificationPermission(): Promise<NotificationPermission | "unsupported"> {
  if (!("Notification" in window)) return "unsupported";
  if (Notification.permission === "default") return Notification.requestPermission();
  return Notification.permission;
}

export function notifyReminder(item: { text?: string; sensitive?: boolean }): Notification | null {
  if (!("Notification" in window) || Notification.permission !== "granted") return null;
  const body = item.sensitive ? "有一条敏感提醒，请打开私密通道查看" : (item.text || "有一条提醒");
  return new Notification("AI 后台秘书", { body, tag: "abs-reminder" });
}
