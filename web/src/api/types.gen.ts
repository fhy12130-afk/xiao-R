/* eslint-disable */
/**
 * Generated v0.3 contract types.
 *
 * Source: core/contracts (Pydantic) / OpenAPI v0.3.
 * Do not edit by hand; run `npm run gen:types` after changing a contract.
 */

export type Modality = "text" | "image" | "audio" | "video" | "mixed";
export type Trust = "trusted" | "untrusted";
export type Author = "self" | "other" | "system";
export type RiskLevel = "low" | "medium" | "high" | "critical";
export type MemoryKind = "commitment" | "preference" | "fact";
export type MemoryStatus = "pending_confirm" | "active" | "paused" | "done" | "dismissed";

export interface Source {
  type: string;
  name?: string | null;
  uri?: string | null;
}

export interface SourceRef {
  type: string;
  value: string;
}

export interface Conversation {
  platform: string;
  id: string;
  title?: string | null;
}

export interface ContextItem {
  id?: string | null;
  modality: Modality;
  source: Source;
  timestamp: string;
  content: string;
  structured_fields: Record<string, unknown>;
  source_ref?: SourceRef | null;
  embedding_ref?: string | null;
  tags: string[];
  confidence: number;
  created_at?: string | null;
  plugin_id: string;
  trust: Trust;
  author: Author;
  conversation?: Conversation | null;
  retain_until?: string | null;
}

export interface MemoryItem {
  id: string;
  handle: number;
  kind: MemoryKind;
  category: string;
  title: string;
  content: string;
  obj?: string | null;
  domains: string[];
  sensitivity: "normal" | "sensitive";
  status: MemoryStatus;
  counterpart?: string | null;
  direction?: "i_promised" | "entrusted_to_me" | "appointment" | "self" | null;
  due_at?: string | null;
  due_has_time: boolean;
  recurrence?: "daily" | "weekdays" | "weekly" | "monthly" | "yearly" | null;
  source_context_id: string;
  confidence: number;
  created_at: string;
  updated_at: string;
  confirmed_at?: string | null;
  origin: "chat" | "passive" | "learning" | "agent";
  plugin_id?: string | null;
  reason: string;
  evidence_ids: string[];
  dedupe_key: string;
  updates_memory_id?: string | null;
  expires_at?: string | null;
}

/** Candidate is the pending_confirm view of a MemoryItem. */
export type Candidate = MemoryItem;

export interface Reminder {
  id: string;
  memory_id: string;
  kind: "due" | "followup" | "snooze" | "overdue";
  fire_at: string;
  status: "scheduled" | "fired" | "done" | "snoozed" | "dismissed" | "cancelled";
  reason: string;
  fired_at?: string | null;
}

export interface CareDecision {
  id: string;
  trigger: "message" | "reminder" | "brief";
  outcome: "silent" | "ask" | "suggest" | "remind";
  memory_ids: string[];
  reason: string;
  context_id?: string | null;
  created_at: string;
  reaction?: string | null;
}

export interface ActionRequest {
  action_id?: string | null;
  action_type: string;
  task_desc: string;
  params: Record<string, unknown>;
  context_ids: string[];
  requested_by: Record<string, string>;
  risk_level?: RiskLevel | null;
  requires_confirmation?: boolean | null;
  created_at?: string | null;
}

export interface ActionResult {
  action_id: string;
  status: "completed" | "requires_confirmation" | "failed" | "denied" | "cancelled";
  result?: Record<string, unknown> | null;
  confirmation?: { title: string; message: string; risk_level: RiskLevel } | null;
  error?: { code: string; message: string; retryable: boolean } | null;
  log_ref?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface Approval {
  id: string;
  kind: "save" | "action" | "plan" | "profile";
  title: string;
  detail: string;
  risk: RiskLevel;
  reason: string;
  evidence_ids: string[];
  reversible: boolean;
  payload_ref: string;
  presentation: "inline" | "inbox" | "toast" | "modal";
  status: "pending" | "approved" | "rejected" | "expired" | "edited";
  requested_by: { type: "user" | "engine" | "agent" | "plugin"; id: string };
  created_at: string;
  expires_at?: string | null;
  resolved_at?: string | null;
}

export interface Budget { usd: number; seconds: number }
export interface Spent { usd: number; seconds: number; tokens: number }
export interface SubTaskResult { summary: string; sources: string[] }

export interface SubTask {
  id: string;
  goal: string;
  depends_on: string[];
  tools: string[];
  model_role: "planner" | "worker" | "fast" | "local";
  success_check: string;
  max_steps: number;
  tainted: boolean;
  status: "waiting" | "running" | "done" | "failed" | "skipped";
  result?: SubTaskResult | null;
}

export interface Plan {
  summary: string;
  subtasks: SubTask[];
  risk_ceiling: string;
  est_usd: number;
  est_seconds: number;
  questions?: string[] | null;
}

export interface TaskReport {
  summary: string;
  per_subtask: Array<{ id: string; summary: string }>;
  actions_taken: string[];
  pending_approvals: string[];
  sources: string[];
  cost: { usd: number; seconds: number };
}

export interface Task {
  id: string;
  request: string;
  context_id: string;
  complexity: "S0" | "S1" | "S2" | "S3" | "clarify";
  status: "planning" | "awaiting_approval" | "running" | "verifying" | "done" | "failed" | "cancelled";
  plan?: Plan | null;
  report?: TaskReport | null;
  budget: Budget;
  spent: Spent;
  created_at: string;
  updated_at: string;
}

export interface ToolCall {
  id: string;
  subtask_id: string;
  tool: string;
  args_digest: string;
  risk: string;
  approval_id?: string | null;
  idempotency_key: string;
  outcome: "ok" | "denied" | "failed";
  ms: number;
}

export interface ProfileTrait {
  id: string;
  domain: "schedule" | "reminder" | "communication" | "food" | "travel" | "work" | "people" | "device" | "shopping" | "other";
  key: string;
  value: string;
  statement: string;
  origin: "explicit" | "inferred";
  status: "proposed" | "active" | "paused" | "rejected" | "review";
  confidence: number;
  evidence_ids: string[];
  applies_to: Array<"reminder_timing" | "care" | "style" | "planner" | "retrieval">;
  sensitive: boolean;
  first_seen: string;
  last_seen: string;
  half_life_days: number;
}

export interface Signal {
  id: string;
  type: "reminder_reaction" | "candidate_decision" | "edit" | "task_feedback" | "device_event" | "active_time" | "reply_style" | "source_rule";
  subject_id?: string | null;
  value: string;
  ts: string;
  plugin_id?: string | null;
}

export interface PluginRuntime { type: "stdio" | "http"; command?: string[] | null; url?: string | null }
export interface PluginPermissions { data_read: string[]; data_write: string[]; network: string[]; secrets: string[] }
export interface PluginTool { name: string; category: string }
export interface PluginManifest {
  id: string;
  name: string;
  version: string;
  kind: Array<"source" | "capability" | "channel">;
  runtime: PluginRuntime;
  permissions: PluginPermissions;
  tools?: PluginTool[] | null;
  config_schema: Record<string, unknown>;
  retention_days?: number | null;
  homepage?: string | null;
  sha256?: string | null;
}
export interface PluginGrant {
  plugin_id: string;
  manifest_sha256: string;
  granted: Record<string, unknown>;
  granted_at: string;
  revoked_at?: string | null;
}

export interface Event {
  event_id: string;
  type: "candidate.created" | "candidate.resolved" | "approval.requested" | "approval.resolved" | "reminder.fired" | "surface.created" | "task.updated" | "subtask.updated" | "task.report" | "profile.proposed" | "plugin.health" | "memory.changed";
  created_at: string;
  payload: Record<string, unknown>;
  sensitive: boolean;
}

export interface APIError { code: string; message: string; retryable: boolean }
export interface APIEnvelope<T> { ok: boolean; data: T | null; error: APIError | null; request_id: string }
