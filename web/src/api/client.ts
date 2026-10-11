import type { Approval, Candidate, MemoryItem, PluginManifest, PluginGrant, ProfileTrait, Reminder, Task } from "./types.gen";

export type ApiEnvelope<T> = { ok: boolean; data: T; error: { code: string; message: string } | null; request_id: string };
export type MessageTurn = { reply: string; proposed: Candidate[]; saved: Candidate[]; suggestions: unknown[]; reminders: unknown[] };
export type MemoryRecord = MemoryItem & { source_text?: string | null };
export type PersonGroup = { name: string; memories: MemoryRecord[] };
export type ReminderRecord = Reminder & { memory?: MemoryRecord | null };
export type Settings = {
  proactivity: "quiet" | "standard" | "active";
  persona: string;
  personas: string[];
  llm: boolean;
  risk_table: Record<string, string>;
  channel_private: boolean;
  llm_share_sensitive: boolean;
  vault_dir: string;
  data_dir: string;
};
export type PluginRecord = Pick<PluginManifest, "id" | "name" | "version" | "kind" | "runtime" | "permissions" | "tools"> & {
  digest: string;
  authorized: boolean;
  health: { plugin_id: string; status: string; last_error?: string | null; calls: number; rejected: number; truncated: number; tools: Array<{ name: string; category: string }> };
};

const headers = { "Content-Type": "application/json", "X-ABS-Client": "web-m2" };

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/v1${path}`, { ...init, headers: { ...headers, ...(init.headers || {}) } });
  const body = await response.json() as ApiEnvelope<T>;
  if (!response.ok || !body.ok) throw new Error(body.error?.message || `请求失败 (${response.status})`);
  return body.data;
}

export const api = {
  approvals: (status = "pending") => request<{ items: Approval[]; unread?: number }>(`/approvals?status=${encodeURIComponent(status)}`),
  inbox: () => request<{ items: Approval[]; unread: number; sources: string[] }>("/inbox"),
  resolveApproval: (id: string, decision: "approve" | "reject" | "edit", fields: Record<string, unknown> = {}) =>
    request<{ approval: Approval }>(`/approvals/${encodeURIComponent(id)}`, {
      method: "POST", body: JSON.stringify({ decision, fields }),
    }),
  tasks: (status?: Task["status"]) => request<{ items: Task[] }>(`/tasks${status ? `?status=${encodeURIComponent(status)}` : ""}`),
  task: (id: string) => request<{ task: Task }>(`/tasks/${encodeURIComponent(id)}`),
  cancelTask: (id: string) => request<{ task: Task }>(`/tasks/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
  retryTask: (id: string) => request<{ task: Task }>(`/tasks/${encodeURIComponent(id)}/retry`, { method: "POST" }),
  profiles: (status?: ProfileTrait["status"]) => request<{ items: ProfileTrait[]; learning_paused: boolean }>(`/profile/traits${status ? `?status=${encodeURIComponent(status)}` : ""}`),
  createProfile: (trait: Partial<ProfileTrait> & Pick<ProfileTrait, "domain" | "key" | "statement">) =>
    request<{ trait: ProfileTrait }>("/profile/traits", { method: "POST", body: JSON.stringify(trait) }),
  updateProfile: (id: string, fields: Partial<ProfileTrait>) =>
    request<{ trait: ProfileTrait }>(`/profile/traits/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(fields) }),
  pauseProfile: (id: string) => request<{ trait: ProfileTrait }>(`/profile/traits/${encodeURIComponent(id)}/pause`, { method: "POST" }),
  deleteProfile: (id: string) => request<{ deleted: boolean }>(`/profile/traits/${encodeURIComponent(id)}`, { method: "DELETE" }),
  profileExport: () => request<Record<string, unknown>>("/profile/export"),
  learningPause: (paused?: boolean) => paused === undefined
    ? request<{ paused: boolean }>("/profile/pause")
    : request<{ paused: boolean }>("/profile/pause", { method: "POST", body: JSON.stringify({ paused }) }),
  memories: (status = "active,paused,pending_confirm", q = "") =>
    request<{ items: MemoryRecord[]; vault_dir: string }>(`/memories?status=${encodeURIComponent(status)}&q=${encodeURIComponent(q)}`),
  patchMemory: (ref: string, fields: Record<string, unknown>) =>
    request<{ memory: MemoryRecord; message?: string }>(`/memories/${encodeURIComponent(ref)}`, {
      method: "PATCH", body: JSON.stringify(fields),
    }),
  deleteMemory: (ref: string, confirm = false) =>
    request<Record<string, unknown>>(`/memories/${encodeURIComponent(ref)}?confirm=${String(confirm)}`, { method: "DELETE" }),
  memoryFeedback: (ref: string, action: "done" | "snooze" | "dismiss", minutes = 60) =>
    request<{ message: string }>(`/memories/${encodeURIComponent(ref)}/feedback`, {
      method: "POST", body: JSON.stringify({ action, minutes }),
    }),
  people: () => request<{ items: PersonGroup[] }>("/people"),
  reminders: () => request<{ upcoming: ReminderRecord[]; awaiting_reaction: ReminderRecord[] }>("/reminders"),
  settings: () => request<Settings>("/settings"),
  updateSettings: (fields: Record<string, unknown>) =>
    request<{ messages: string[] }>("/settings", { method: "PATCH", body: JSON.stringify(fields) }),
  vaultSync: () => request<{ notes: string[]; vault_dir: string }>("/vault/sync", { method: "POST" }),
  exportData: () => request<Record<string, unknown>>("/data/export", { method: "POST" }),
  plugins: () => request<{ items: PluginRecord[] }>("/plugins"),
  installPlugin: (path: string) => request<{ manifest: PluginManifest; digest: string; status: string }>("/plugins/install", {
    method: "POST", body: JSON.stringify({ path }),
  }),
  grantPlugin: (pluginId: string, granted: PluginManifest["permissions"]) =>
    request<{ grant: PluginGrant }>(`/plugins/${encodeURIComponent(pluginId)}/grant`, {
      method: "POST", body: JSON.stringify({ granted }),
    }),
  disablePlugin: (pluginId: string) => request<{ plugin_id: string; status: string }>(`/plugins/${encodeURIComponent(pluginId)}/disable`, { method: "POST" }),
  async messageStream(text: string, onMessage: (turn: MessageTurn) => void): Promise<void> {
    const response = await fetch("/api/v1/message/stream", { method: "POST", headers, body: JSON.stringify({ text }) });
    if (!response.ok || !response.body) throw new Error(`消息流失败 (${response.status})`);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const part = await reader.read();
      buffer += decoder.decode(part.value || new Uint8Array(), { stream: !part.done });
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() || "";
      for (const block of blocks) {
        const line = block.split("\n").find((item) => item.startsWith("data: "));
        if (!line || line === "data: {}") continue;
        const envelope = JSON.parse(line.slice(6)) as ApiEnvelope<MessageTurn>;
        if (!envelope.ok) throw new Error(envelope.error?.message || "消息处理失败");
        onMessage(envelope.data);
      }
      if (part.done) break;
    }
  },
};
