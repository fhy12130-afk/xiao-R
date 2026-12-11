/**
 * Unified API Client strictly aligned with xiaor-cluster/workbench/API_SPEC.md (v1).
 */

function showLogin() {
  if (document.getElementById('workbench-login')) return;
  const dialog = document.createElement('dialog');
  dialog.id = 'workbench-login';
  dialog.innerHTML = `
    <form>
      <label>工作台令牌 <input class="input" type="password" autocomplete="current-password" required></label>
      <p role="alert"></p>
      <button class="btn btn-primary" type="submit">登录工作台</button>
    </form>`;
  dialog.addEventListener('close', () => dialog.remove(), { once: true });
  dialog.querySelector('form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const input = dialog.querySelector('input');
    try {
      const response = await fetch('/api/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: input.value }),
      });
      if (response.ok) {
        input.value = '';
        window.location.reload();
      } else {
        dialog.querySelector('[role=alert]').textContent = '登录失败，请检查工作台令牌。';
        input.select();
      }
    } catch {
      dialog.querySelector('[role=alert]').textContent = '连接失败，请重试。';
    }
  });
  document.body.append(dialog);
  dialog.showModal();
}

async function request(url, options = {}) {
  const opts = {
    cache: 'no-store',
    ...options,
    headers: {
      ...(options.body && !(options.body instanceof FormData)
        ? { 'Content-Type': 'application/json' }
        : {}),
      ...(options.headers || {}),
    },
  };
  if (opts.body && typeof opts.body === 'object' && !(opts.body instanceof FormData)) {
    opts.body = JSON.stringify(opts.body);
  }

  let res;
  try {
    res = await fetch(url, opts);
  } catch (err) {
    throw new Error(`无法连接中枢后端：${err.message || '网络异常'}`);
  }

  if (res.status === 401) showLogin();
  let data = null;
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    data = await res.json().catch(() => null);
  } else {
    const text = await res.text().catch(() => '');
    data = { ok: res.ok, raw: text };
  }

  if (!res.ok || (data && data.ok === false)) {
    const msg = data?.error || data?.detail || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.code = data?.code || '';
    err.data = data;
    throw err;
  }
  return data;
}

/**
 * Generic SSE stream reader over Fetch (works for both POST /send and GET /stream).
 * Parses `event: <name>` and `data: <json>` frames accurately across arbitrary TCP chunks.
 */
async function consumeSSE(url, options, handlers = {}) {
  const { onEvent, onError, signal } = handlers;
  const res = await fetch(url, {
    ...options,
    cache: 'no-store',
    signal,
    headers: {
      Accept: 'text/event-stream',
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      ...(options.headers || {}),
    },
  });

  if (!res.ok) {
    if (res.status === 401) showLogin();
    let msg = `HTTP ${res.status}`;
    try {
      const errData = await res.json();
      msg = errData.error || msg;
    } catch {}
    throw new Error(msg);
  }

  if (!res.body) throw new Error('浏览器不支持流式响应');

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const dispatchFrame = (frame) => {
    if (!frame.trim()) return;
    let eventName = 'message';
    const dataLines = [];
    for (const rawLine of frame.split(/\r?\n/)) {
      if (!rawLine || rawLine.startsWith(':')) continue; // keepalive comment
      const idx = rawLine.indexOf(':');
      if (idx === -1) continue;
      const field = rawLine.slice(0, idx).trim();
      const val = rawLine.slice(idx + 1).replace(/^ /, '');
      if (field === 'event') eventName = val;
      else if (field === 'data') dataLines.push(val);
    }
    if (!dataLines.length) return;
    const rawData = dataLines.join('\n');
    let parsed = rawData;
    try {
      parsed = JSON.parse(rawData);
    } catch {}
    if (onEvent) onEvent(eventName, parsed);
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() || '';
      for (const frame of parts) {
        dispatchFrame(frame);
      }
    }
    if (buffer.trim()) dispatchFrame(buffer);
  } catch (err) {
    if (err.name === 'AbortError') return;
    if (onError) onError(err);
    throw err;
  } finally {
    try { reader.releaseLock(); } catch {}
  }
}

export const api = {
  // 0. Health
  health: () => request('/api/health'),

  // 1. Overview
  getOverview: (fresh = false) => request(`/api/overview?fresh=${fresh ? 1 : 0}`),
  refreshOverview: () => request('/api/overview/refresh', { method: 'POST' }),
  getEvolveAlerts: (unread = true, limit = 30) =>
    request(`/api/evolve/alerts?unread=${unread ? 1 : 0}&limit=${encodeURIComponent(limit)}`),
  ackEvolveAlert: (id) => request(`/api/evolve/alerts/${encodeURIComponent(id)}/ack`, { method: 'POST' }),
  getEvolveStatus: () => request('/api/evolve/status'),

  // 2. Chat & Workers
  getTargets: () => request('/api/chat/targets'),
  getTargetOverview: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/overview`),
  getSessions: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/sessions`),
  getTranscript: (target, sid, limit = 500, jobId = '') => {
    const q = new URLSearchParams({ limit: String(limit) });
    if (jobId) q.set('job', jobId);
    return request(`/api/chat/targets/${encodeURIComponent(target)}/sessions/${encodeURIComponent(sid)}/transcript?${q}`);
  },
  patchSession: (target, sid, patch) =>
    request(`/api/chat/targets/${encodeURIComponent(target)}/sessions/${encodeURIComponent(sid)}`, {
      method: 'PATCH',
      body: patch,
    }),
  deleteSession: (target, sid) =>
    request(`/api/chat/targets/${encodeURIComponent(target)}/sessions/${encodeURIComponent(sid)}`, {
      method: 'DELETE',
    }),
  getTodos: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/todos`),
  getCommands: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/commands`),
  getJobs: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/jobs`),
  getTargetConfig: (target) => request(`/api/chat/targets/${encodeURIComponent(target)}/config`),
  patchTargetConfig: (target, body) =>
    request(`/api/chat/targets/${encodeURIComponent(target)}/config`, {
      method: 'PATCH',
      body,
    }),
  setSchedule: (target, action, reason = '') =>
    request(`/api/chat/targets/${encodeURIComponent(target)}/schedule`, {
      method: 'POST',
      body: { action, reason },
    }),
  sendChatSSE: (target, payload, handlers) =>
    consumeSSE(
      `/api/chat/targets/${encodeURIComponent(target)}/send`,
      { method: 'POST', body: JSON.stringify(payload) },
      handlers
    ),
  streamJobSSE: (jobId, offset = 0, handlers) =>
    consumeSSE(
      `/api/chat/jobs/${encodeURIComponent(jobId)}/stream?offset=${offset}`,
      { method: 'GET' },
      handlers
    ),
  injectJob: (jobId, text) =>
    request(`/api/chat/jobs/${encodeURIComponent(jobId)}/inject`, {
      method: 'POST',
      body: { text },
    }),
  cancelJob: (jobId) =>
    request(`/api/chat/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: 'POST',
    }),
  uploadFiles: (files) => {
    const fd = new FormData();
    for (const f of files) {
      fd.append('files', f, f.name || `paste-${Date.now()}.png`);
    }
    return request('/api/chat/upload', { method: 'POST', body: fd });
  },

  // 3. Shared Agent Mail
  getMailStatus: () => request('/api/mail/status'),
  getMailRecent: (limit = 15) => request(`/api/mail/recent?limit=${limit}`),
  getMailIdentities: () => request('/api/mail/identities'),

  // 4. Shared Memory Center
  getMemoryStatus: () => request('/api/memory/status'),
  getMemoryFiles: (q = '', includeEntries = true) => {
    const params = new URLSearchParams({ include_entries: includeEntries ? '1' : '0' });
    if (q) params.set('q', q);
    return request(`/api/memory/files?${params}`);
  },
  getMemoryFile: (name) => request(`/api/memory/files/${encodeURIComponent(name)}`),
  addMemoryEntry: (name, text, autoDate = true) =>
    request(`/api/memory/files/${encodeURIComponent(name)}/entries`, {
      method: 'POST',
      body: { text, auto_date: autoDate },
    }),
  updateMemoryEntry: (name, entryId, text) =>
    request(`/api/memory/files/${encodeURIComponent(name)}/entries/${encodeURIComponent(entryId)}`, {
      method: 'PUT',
      body: { text },
    }),
  deleteMemoryEntry: (name, entryId) =>
    request(`/api/memory/files/${encodeURIComponent(name)}/entries/${encodeURIComponent(entryId)}`, {
      method: 'DELETE',
    }),
  saveMemoryFile: (name, content) =>
    request(`/api/memory/files/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: { content },
    }),
  deleteMemoryFile: (name) =>
    request(`/api/memory/files/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
  getMemoryTrash: () => request('/api/memory/trash'),
  restoreMemoryTrash: (trashId) =>
    request(`/api/memory/trash/${encodeURIComponent(trashId)}/restore`, { method: 'POST' }),
  getMemoryConflicts: () => request('/api/memory/conflicts'),
  resolveMemoryConflict: (filename, payload) =>
    request(`/api/memory/conflicts/${encodeURIComponent(filename)}/resolve`, {
      method: 'POST',
      body: payload,
    }),
  syncMemory: () => request('/api/memory/sync', { method: 'POST' }),

  // 5. Skills & MCP Center
  getSkillsStatus: () => request('/api/skills/status'),
  getSkillsMatrix: () => request('/api/skills/matrix'),
  toggleSkillMatrix: (targetId, skillId, enabled, apply = true) =>
    request('/api/skills/matrix/toggle', {
      method: 'POST',
      body: { target_id: targetId, skill_id: skillId, enabled, apply },
    }),
  syncSkills: (action = 'both') =>
    request('/api/skills/sync', {
      method: 'POST',
      body: { action },
    }),
  getSkillDoc: (category, name) =>
    request(`/api/skills/doc/${encodeURIComponent(category)}/${encodeURIComponent(name)}`),
  saveSkillDoc: (category, name, content, sync = false) =>
    request(`/api/skills/doc/${encodeURIComponent(category)}/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: { content, sync },
    }),
  getMcpTargets: () => request('/api/mcp/targets'),
  toggleMcpServer: (target, name, enabled) =>
    request(`/api/mcp/targets/${encodeURIComponent(target)}/toggle`, {
      method: 'POST',
      body: { name, enabled },
    }),
  saveMcpServer: (target, payload) =>
    request(`/api/mcp/targets/${encodeURIComponent(target)}/servers`, {
      method: 'POST',
      body: payload,
    }),
  deleteMcpServer: (target, name) =>
    request(`/api/mcp/targets/${encodeURIComponent(target)}/servers/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
  checkMcpTarget: (target) =>
    request(`/api/mcp/targets/${encodeURIComponent(target)}/check`, { method: 'POST' }),

  // 6. Patrol & Timers Center
  getPatrolConfig: () => request('/api/patrol/config'),
  savePatrolConfig: (payload) =>
    request('/api/patrol/config', { method: 'PUT', body: payload }),
  runPatrol: (mode = 'check', dryRun = true) =>
    request('/api/patrol/run', { method: 'POST', body: { mode, dry_run: dryRun } }),
  getPatrolTimers: (status = 'open') =>
    request(`/api/patrol/timers?status=${encodeURIComponent(status)}`),
  createPatrolTimer: (payload) =>
    request('/api/patrol/timers', { method: 'POST', body: payload }),
  deletePatrolTimer: (timerId) =>
    request(`/api/patrol/timers/${encodeURIComponent(timerId)}`, { method: 'DELETE' }),
  getPatrolHistory: (limit = 30) => request(`/api/patrol/history?limit=${limit}`),
};
