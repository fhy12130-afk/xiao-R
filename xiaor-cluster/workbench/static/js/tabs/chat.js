import { api } from '../api.js';
import { icon } from '../icons.js';
import { state, setBadge } from '../state.js';
import {
  esc,
  renderMarkdown,
  formatRelativeTime,
  formatTokens,
  formatBytes,
  shortAutoTitle,
  showToast,
  openModal,
  lsGet,
  lsSet,
} from '../utils.js';

let container = null;
let pollTimer = null;
let viewRevision = 0;

const chatState = {
  targets: [],
  currentTarget: 'router',
  sessions: [],
  currentSid: null, // null = 新会话
  history: [],      // HistMsg[] from transcript
  liveMessages: [], // Live streaming turns
  commands: null,
  todos: { todos: [], source: '', board: '' },
  config: null,
  jobs: [],
  runningSids: new Set(),
  togglingSched: new Set(),
  sessionSearch: '',
  collapsedAuto: lsGet('xiaor.chat.collapsedAuto', true),
  tokens: 0,
  percent: 0,
  model: '',
  streaming: false,
  currentJobId: null,
  abortController: null,
  attachments: [], // {name, orig_name, path, size, is_image, preview_url}
  uploading: false,
  slashOpen: false,
  slashIdx: 0,
  showTodos: false,
  mobilePane: null, // null | 'targets' | 'sessions'
};

const AUTO_INITIATORS = new Set(['router', 'cron', 'weclaw']);

function targetDisplayName(name) {
  if (name === 'router') return '小r (router)';
  if (name === 'xiao3') return '小3 (本地 Qwen4)';
  return name;
}

function targetAvatarInner(name) {
  if (name === 'router') return '<img src="/icons/avatar-64.png?v=20261209" alt="小r" />';
  if (name === 'xiao3') return '<span style="display:flex;align-items:center;justify-content:center;width:100%;height:100%;background:linear-gradient(135deg,#7c3aed,#db2777);color:#fff;font-weight:700;border-radius:inherit">小3</span>';
  return esc((name || '?').slice(0, 2).toUpperCase());
}

function getCurrentTargetObj() {
  return chatState.targets.find((t) => t.name === chatState.currentTarget) || null;
}

/** Merge consecutive non-user history rows so tool chains group cleanly (matches Router.app). */
function mergeHistory(messages) {
  const out = [];
  for (const m of messages || []) {
    if (m.role === 'user') {
      out.push({ role: 'user', ts: m.ts || '', blocks: [...(m.blocks || [])] });
      continue;
    }
    const last = out[out.length - 1];
    if (last && last.role !== 'user') {
      last.blocks.push(...(m.blocks || []));
    } else {
      out.push({ role: 'assistant', ts: m.ts || '', blocks: [...(m.blocks || [])] });
    }
  }
  return out;
}

/** Group consecutive tool/thinking/result blocks into collapsible tool groups. */
function segmentBlocks(blocks) {
  const result = [];
  let run = [];

  const flush = () => {
    if (!run.length) return;
    if (run.some((b) => b.kind === 'tool')) {
      result.push({ type: 'tools', blocks: run });
    } else {
      for (const b of run) result.push({ type: 'single', block: b });
    }
    run = [];
  };

  for (const raw of blocks || []) {
    const b = { ...raw };
    if (b.kind === 'tool' || b.kind === 'thinking') {
      run.push(b);
    } else if (b.kind === 'result') {
      const pending = [...run].reverse().find((x) => x.kind === 'tool' && x.output === undefined);
      if (pending) {
        pending.output = b.text || '';
        if (b.error) pending.error = true;
      } else {
        flush();
        result.push({ type: 'single', block: { kind: 'tool', name: '结果', text: '', output: b.text || '', error: !!b.error } });
      }
    } else {
      flush();
      result.push({ type: 'single', block: b });
    }
  }
  flush();
  return result;
}

function renderThinkingCapsule(text) {
  if (!text) return '';
  return `
    <details class="thinking-capsule">
      <summary>
        <span class="chev">${icon('chevronRight', 13)}</span>
        ${icon('sparkles', 13)}
        <span>思考过程</span>
        <span style="color:var(--text-tertiary);font-size:11px;margin-left:4px">${esc(text.length)} 字</span>
      </summary>
      <div class="thinking-body">${esc(text)}</div>
    </details>`;
}

function renderToolGroup(blocks) {
  const tools = blocks.filter((b) => b.kind === 'tool');
  const failCount = tools.filter((b) => b.error).length;
  const label = tools.length === 1
    ? `调用了 1 个工具：${tools[0].name || 'tool'}`
    : `连续调用了 ${tools.length} 个工具`;

  return `
    <details class="tool-group">
      <summary>
        <span class="chev">${icon('chevronRight', 13)}</span>
        ${icon('wrench', 13)}
        <span style="${failCount ? 'color:var(--amber-text)' : ''}">${esc(label)}${failCount ? `（${failCount} 项报错）` : ''}</span>
      </summary>
      <div class="tool-group-list">
        ${blocks.map((b) => {
          if (b.kind === 'thinking') return renderThinkingCapsule(b.text);
          return `
            <details class="tool-item ${b.error ? 'is-error' : ''}">
              <summary>
                <span>${icon(b.error ? 'alertTriangle' : 'terminal', 12)}</span>
                <span class="tool-name">${esc(b.name || 'tool')}</span>
                <span class="tool-arg" title="${esc(b.text || '')}">${esc((b.text || '').split('\n')[0])}</span>
              </summary>
              ${(b.text && b.text.includes('\n')) ? `<pre class="tool-output">${esc(b.text)}</pre>` : ''}
              ${b.output ? `<pre class="tool-output">${esc(b.output)}</pre>` : ''}
            </details>`;
        }).join('')}
      </div>
    </details>`;
}

function renderAssistantBlocks(blocks, finished = true) {
  const segs = segmentBlocks(blocks);
  let html = '';
  for (const seg of segs) {
    if (seg.type === 'tools') {
      html += renderToolGroup(seg.blocks);
    } else {
      const b = seg.block;
      if (b.kind === 'thinking') {
        html += renderThinkingCapsule(b.text);
      } else if (b.kind === 'error') {
        html += `<div class="error-block">${esc(b.text || '执行出错')}</div>`;
      } else if (b.kind === 'tool') {
        html += renderToolGroup([b]);
      } else if (b.text) {
        html += `<div class="md-body">${renderMarkdown(b.text)}</div>`;
      }
    }
  }
  if (!finished && !html) {
    html += '<div class="typing-dots"><span></span><span></span><span></span></div>';
  } else if (!finished) {
    html += '<div class="typing-dots" style="padding-top:2px"><span></span><span></span><span></span></div>';
  }
  return html;
}

function getSlashCommands() {
  const out = [
    { cmd: '/btw', desc: '旁支提问：简短追问不打断主线', kind: 'app' },
    { cmd: '/subtask', desc: '派发独立子任务并带回结果', kind: 'app' },
    { cmd: '/compact', desc: '压缩当前上下文以释放额度', kind: 'builtin' },
    { cmd: '/clear', desc: '清空并新建一段全新会话', kind: 'app' },
  ];
  const seen = new Set(out.map((x) => x.cmd));
  for (const b of chatState.commands?.builtin || []) {
    const c = '/' + b.name;
    if (!seen.has(c)) {
      seen.add(c);
      out.push({ cmd: c, desc: b.description || '内建命令', kind: 'builtin' });
    }
  }
  for (const sk of chatState.commands?.skills || []) {
    const c = '/' + sk.name;
    if (!seen.has(c)) {
      seen.add(c);
      out.push({ cmd: c, desc: sk.description || '已启用 Skill', kind: 'skill' });
    }
  }
  return out;
}

function getFilteredSlash(draft) {
  const head = draft.slice(1).split(/\s+/)[0].toLowerCase();
  const all = getSlashCommands();
  if (!head) return all;
  return all.filter((x) => x.cmd.slice(1).toLowerCase().includes(head));
}

function renderShell() {
  container.innerHTML = `
    <div class="chat-layout">
      <!-- Column 1: Targets (Router + Workers with PAUSE switch) -->
      <aside class="chat-targets-col" id="chat-targets-col">
        <div class="pane-header">
          <div class="pane-title">${icon('server', 14)} 目标与 Worker</div>
          <button class="icon-btn subtle" id="chat-refresh-targets" title="刷新目标状态">${icon('refresh', 14)}</button>
        </div>
        <div class="pane-scroll" id="chat-targets-list"></div>
      </aside>

      <!-- Column 2: Sessions -->
      <aside class="chat-sessions-col" id="chat-sessions-col">
        <div class="pane-header">
          <div class="pane-title" id="chat-sessions-heading">会话列表</div>
          <button class="btn btn-primary btn-xs" id="chat-new-session" title="新建会话">
            ${icon('plus', 12)} 新会话
          </button>
        </div>
        <div style="padding:8px 8px 4px">
          <div class="search-wrap">
            <span class="search-icon">${icon('search', 13)}</span>
            <input type="text" class="input input-sm" id="chat-session-search" placeholder="筛选会话标题…" />
          </div>
        </div>
        <div class="pane-scroll" id="chat-sessions-list"></div>
      </aside>

      <!-- Column 3: Conversation Stream & Composer -->
      <div class="chat-main-col" id="chat-main-col">
        <div class="chat-header" id="chat-header"></div>
        <div id="chat-todos-drawer" class="hidden" style="border-bottom:1px solid var(--border-subtle);background:var(--bg-app);padding:10px 16px;max-height:180px;overflow-y:auto"></div>

        <div class="chat-stream" id="chat-stream">
          <div class="chat-stream-inner" id="chat-stream-inner"></div>
          <div class="chat-drop-overlay hidden" id="chat-drop-overlay">松开鼠标上传图片或文件到对话</div>
        </div>

        <div class="composer-area">
          <div class="composer-inner">
            <div class="slash-popover hidden" id="chat-slash-popover"></div>
            <div class="attach-chips hidden" id="chat-attach-chips"></div>
            <div class="slash-bar" id="chat-slash-bar"></div>

            <div class="composer-box">
              <input type="file" id="chat-file-input" class="hidden" multiple />
              <button type="button" class="icon-btn" id="chat-btn-attach" title="上传文件或图片（也支持拖拽与 Ctrl/⌘+V 粘贴图片）">
                ${icon('paperclip', 16)}
              </button>
              <textarea
                id="chat-input"
                class="composer-input"
                rows="1"
                placeholder="给小r 发消息… Enter 发送，Shift+Enter 换行，输入 / 调出斜杠命令"
              ></textarea>
              <button type="button" class="icon-btn hidden" id="chat-btn-stop" title="停止生成" style="color:var(--red)">
                ${icon('stop', 16)}
              </button>
              <button type="button" class="btn btn-primary btn-sm" id="chat-btn-send" style="height:30px;padding:0 11px">
                ${icon('arrowUp', 15)}
              </button>
            </div>

            <div class="composer-foot" id="chat-composer-foot"></div>
          </div>
        </div>
      </div>
    </div>`;

  bindStaticEvents();
  renderAllPanes();
}

function renderTargetsPane() {
  const list = container?.querySelector('#chat-targets-list');
  if (!list) return;

  const routers = chatState.targets.filter((t) => t.name === 'router' || t.name === 'xiao3');
  const workers = chatState.targets.filter((t) => t.name !== 'router' && t.name !== 'xiao3');

  const renderRow = (t) => {
    const active = t.name === chatState.currentTarget;
    const failed = t.lastJob?.state === 'failed';
    const dotCls = failed ? 'red' : t.running ? 'green pulse' : t.paused ? 'amber' : '';
    const pct = Number(t.latest?.percent || 0);
    const pctCls = pct >= 75 ? 'danger' : pct >= 50 ? 'warn' : '';
    const toggling = chatState.togglingSched.has(t.name);

    return `
      <div class="target-row ${active ? 'active' : ''} ${t.paused ? 'paused' : ''}" data-select-target="${esc(t.name)}">
        <div class="target-row-top">
          <span class="status-dot ${dotCls}"></span>
          <span class="target-name" title="${esc(t.name)}">${esc(targetDisplayName(t.name))}</span>
          ${t.paused ? '<span class="pill amber" style="font-size:10px;padding:1px 5px">休眠</span>' : ''}
          ${t.kind === 'codex' ? '<span class="pill cyan" style="font-size:10px;padding:1px 5px">codex</span>' : ''}
          ${t.kind === 'local' ? '<span class="pill accent" style="font-size:10px;padding:1px 5px">本地</span>' : ''}
          ${t.sched ? `
            <label class="switch switch-sm" title="${esc(t.paused ? `自动调度已暂停${t.pause_note ? `（${t.pause_note}）` : ''}，点击恢复` : '自动调度运行中，点击切换 PAUSE')}" data-stop-prop>
              <input type="checkbox" data-toggle-sched="${esc(t.name)}" ${!t.paused ? 'checked' : ''} ${toggling ? 'disabled' : ''} />
              <span class="switch-track"></span>
            </label>` : ''}
        </div>
        <div class="target-sub">${esc(t.latest?.title || '还没有会话')}</div>
        ${failed && t.lastJob?.error ? `<div class="target-err" title="${esc(t.lastJob.error)}">⚠ ${esc(t.lastJob.error)}</div>` : ''}
        ${t.latest?.tokens ? `
          <div class="target-ctx">
            <div class="progress-track thin" style="flex:1"><div class="progress-fill ${pctCls}" style="width:${Math.min(100, pct)}%"></div></div>
            <span class="tabular">${pct.toFixed(0)}%</span>
            <span>${esc(t.sessions || 0)}段</span>
          </div>` : ''}
      </div>`;
  };

  if (!chatState.targets.length) {
    list.innerHTML = '<div class="empty-state" style="padding:24px 8px"><div class="empty-state-desc">暂无可用目标</div></div>';
    return;
  }

  list.innerHTML = `
    ${routers.length ? `<div class="list-group-label"><span>主体助手</span></div>${routers.map(renderRow).join('')}` : ''}
    ${workers.length ? `<div class="list-group-label"><span>Workers</span><span>${workers.length}</span></div>${workers.map(renderRow).join('')}` : ''}
  `;

  list.querySelectorAll('[data-stop-prop]').forEach((el) => el.addEventListener('click', (e) => e.stopPropagation()));
  list.querySelectorAll('[data-select-target]').forEach((el) => {
    el.addEventListener('click', () => {
      const name = el.getAttribute('data-select-target');
      chatState.mobilePane = null;
      syncMobilePanes();
      selectTarget(name);
    });
  });
  list.querySelectorAll('[data-toggle-sched]').forEach((input) => {
    input.addEventListener('change', async (e) => {
      e.stopPropagation();
      const name = input.getAttribute('data-toggle-sched');
      const wantRunning = input.checked;
      await toggleTargetSchedule(name, wantRunning);
    });
  });
}

function renderSessionsPane() {
  const list = container?.querySelector('#chat-sessions-list');
  const heading = container?.querySelector('#chat-sessions-heading');
  if (!list) return;
  if (heading) heading.textContent = `${targetDisplayName(chatState.currentTarget)} · 会话`;

  const q = chatState.sessionSearch.trim().toLowerCase();
  const filtered = chatState.sessions.filter((s) => {
    if (!q) return true;
    return (s.title || '').toLowerCase().includes(q) || (s.id || '').toLowerCase().includes(q);
  });

  const pinned = filtered.filter((s) => s.pinned);
  const auto = filtered.filter((s) => !s.pinned && AUTO_INITIATORS.has(s.initiator || ''));
  const normal = filtered.filter((s) => !s.pinned && !AUTO_INITIATORS.has(s.initiator || ''));

  const renderSessionRow = (s) => {
    const active = s.id === chatState.currentSid;
    const isRunning = chatState.runningSids.has(s.id);
    const displayTitle = s.custom_title || (AUTO_INITIATORS.has(s.initiator || '') ? shortAutoTitle(s.title) : (s.title || '未命名会话'));

    return `
      <div class="session-row ${active ? 'active' : ''}" data-select-sid="${esc(s.id)}">
        <div class="session-title-line">
          ${isRunning ? '<span class="spinner" style="width:11px;height:11px;border-width:1.5px"></span>' : ''}
          ${s.pinned ? `<span style="color:var(--accent)">${icon('pin', 11)}</span>` : ''}
          <span class="session-title" title="${esc(displayTitle)}">${esc(displayTitle)}</span>
        </div>
        <div class="session-meta">
          <span>${formatRelativeTime(s.mtime || s.last)}</span>
          <span class="tabular">${s.percent ? `${Number(s.percent).toFixed(0)}%` : `${esc(s.turns || 0)}轮`}</span>
        </div>
        <div class="session-actions">
          <button type="button" class="icon-btn subtle" data-pin-sid="${esc(s.id)}" title="${s.pinned ? '取消置顶' : '置顶'}">${icon('pin', 12)}</button>
          <button type="button" class="icon-btn subtle" data-rename-sid="${esc(s.id)}" title="重命名">${icon('edit', 12)}</button>
          <button type="button" class="icon-btn subtle" data-delete-sid="${esc(s.id)}" title="删除会话" style="color:var(--red)">${icon('trash', 12)}</button>
        </div>
      </div>`;
  };

  const shownAuto = chatState.collapsedAuto
    ? auto.filter((s) => chatState.runningSids.has(s.id) || s.id === chatState.currentSid)
    : auto;
  const autoRunning = auto.filter((s) => chatState.runningSids.has(s.id)).length;

  let html = '';
  if (!chatState.currentSid) {
    html += `
      <div class="session-row active" style="border-style:dashed">
        <div class="session-title-line"><span class="session-title">新会话（草稿）</span></div>
        <div class="session-meta"><span>发送首条消息自动创建</span></div>
      </div>`;
  }

  if (pinned.length) {
    html += `<div class="list-group-label"><span>置顶</span><span>${pinned.length}</span></div>${pinned.map(renderSessionRow).join('')}`;
  }
  if (auto.length) {
    html += `
      <button type="button" class="list-group-toggle" id="chat-toggle-auto">
        <span>${icon(chatState.collapsedAuto ? 'chevronRight' : 'chevronDown', 12)}</span>
        <span style="color:var(--cyan-text)">自动触发</span>
        <span>(${auto.length})</span>
        ${autoRunning ? `<span class="pill green" style="padding:0 5px;font-size:10px">${autoRunning} 运行中</span>` : ''}
      </button>
      ${shownAuto.map(renderSessionRow).join('')}`;
  }
  if (normal.length) {
    html += `<div class="list-group-label"><span>对话记录</span><span>${normal.length}</span></div>${normal.map(renderSessionRow).join('')}`;
  }
  if (!filtered.length && chatState.currentSid) {
    html += '<div class="empty-state" style="padding:24px 10px"><div class="empty-state-desc">没有匹配的会话</div></div>';
  }

  list.innerHTML = html;

  list.querySelector('#chat-toggle-auto')?.addEventListener('click', () => {
    chatState.collapsedAuto = !chatState.collapsedAuto;
    lsSet('xiaor.chat.collapsedAuto', chatState.collapsedAuto);
    renderSessionsPane();
  });

  list.querySelectorAll('[data-select-sid]').forEach((el) => {
    el.addEventListener('click', () => {
      const sid = el.getAttribute('data-select-sid');
      chatState.mobilePane = null;
      syncMobilePanes();
      loadSessionTranscript(sid);
    });
  });

  list.querySelectorAll('[data-pin-sid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const sid = btn.getAttribute('data-pin-sid');
      const s = chatState.sessions.find((x) => x.id === sid);
      if (!s) return;
      try {
        await api.patchSession(chatState.currentTarget, sid, { pinned: !s.pinned });
        s.pinned = !s.pinned;
        renderSessionsPane();
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  });

  list.querySelectorAll('[data-rename-sid]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const sid = btn.getAttribute('data-rename-sid');
      const s = chatState.sessions.find((x) => x.id === sid);
      if (!s) return;
      openModal({
        title: '重命名会话',
        confirmText: '保存',
        bodyHtml: `
          <div class="form-field">
            <label class="form-label">显示标题（留空恢复默认标题）</label>
            <input type="text" class="input" id="rename-sid-input" value="${esc(s.custom_title || s.title || '')}" />
          </div>`,
        onMount: (root) => {
          const inp = root.querySelector('#rename-sid-input');
          inp?.focus();
          inp?.select();
        },
        onConfirm: async (root) => {
          const title = root.querySelector('#rename-sid-input').value.trim();
          await api.patchSession(chatState.currentTarget, sid, { title });
          s.custom_title = title || null;
          s.title = title || s.raw_title || s.title;
          renderSessionsPane();
          showToast('会话已重命名', 'success');
        },
      });
    });
  });

  list.querySelectorAll('[data-delete-sid]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const sid = btn.getAttribute('data-delete-sid');
      const s = chatState.sessions.find((x) => x.id === sid);
      openModal({
        title: '删除会话',
        confirmText: '确认删除',
        danger: true,
        bodyHtml: `<div style="font-size:13px">确定从远端删除会话「<b>${esc(s?.title || sid)}</b>」吗？删除后无法恢复。</div>`,
        onConfirm: async () => {
          await api.deleteSession(chatState.currentTarget, sid);
          chatState.sessions = chatState.sessions.filter((x) => x.id !== sid);
          if (chatState.currentSid === sid) {
            startNewSession();
          } else {
            renderSessionsPane();
          }
          showToast('会话已删除', 'success');
        },
      });
    });
  });
}

function renderChatHeader() {
  const header = container?.querySelector('#chat-header');
  if (!header) return;
  const t = getCurrentTargetObj();
  const todosCount = (chatState.todos?.todos || []).length;

  header.innerHTML = `
    <div class="chat-header-left">
      <div class="mobile-pane-btns">
        <button type="button" class="btn btn-xs" id="mob-btn-targets">目标</button>
        <button type="button" class="btn btn-xs" id="mob-btn-sessions">会话</button>
      </div>
      <div class="agent-avatar" style="width:26px;height:26px;border-radius:7px;font-size:11px">
        ${targetAvatarInner(chatState.currentTarget)}
      </div>
      <div style="min-width:0">
        <div style="display:flex;align-items:center;gap:6px">
          <span class="chat-header-title">${esc(targetDisplayName(chatState.currentTarget))}</span>
          ${t?.paused ? '<span class="pill amber">自动调度已 PAUSE（仍可手动对话）</span>' : ''}
          ${t?.branch && t.branch !== '-' ? `<span class="pill">${icon('gitBranch', 11)} ${esc(t.branch)}</span>` : ''}
        </div>
        ${t?.cwd ? `<div class="chat-header-cwd" title="${esc(t.cwd)}">${esc(t.cwd)}</div>` : ''}
      </div>
    </div>
    <div class="chat-header-right">
      ${chatState.tokens ? `<span class="pill tabular" title="当前会话上下文占用">${esc(formatTokens(chatState.tokens))} · ${Number(chatState.percent || 0).toFixed(1)}%</span>` : ''}
      <button type="button" class="btn btn-xs ${chatState.showTodos ? 'btn-primary' : ''}" id="chat-btn-todos" title="查看任务清单">
        ${icon('listChecks', 13)} 任务${todosCount ? ` (${esc(todosCount)})` : ''}
      </button>
      <button type="button" class="icon-btn subtle" id="chat-btn-reload-tr" title="重新拉取对话记录">${icon('refresh', 14)}</button>
    </div>`;

  header.querySelector('#mob-btn-targets')?.addEventListener('click', () => {
    chatState.mobilePane = chatState.mobilePane === 'targets' ? null : 'targets';
    syncMobilePanes();
  });
  header.querySelector('#mob-btn-sessions')?.addEventListener('click', () => {
    chatState.mobilePane = chatState.mobilePane === 'sessions' ? null : 'sessions';
    syncMobilePanes();
  });
  header.querySelector('#chat-btn-todos')?.addEventListener('click', () => {
    chatState.showTodos = !chatState.showTodos;
    renderTodosDrawer();
    renderChatHeader();
  });
  header.querySelector('#chat-btn-reload-tr')?.addEventListener('click', () => {
    if (chatState.currentSid) loadSessionTranscript(chatState.currentSid);
    else selectTarget(chatState.currentTarget);
  });
}

function renderTodosDrawer() {
  const drawer = container?.querySelector('#chat-todos-drawer');
  if (!drawer) return;
  if (!chatState.showTodos) {
    drawer.classList.add('hidden');
    return;
  }
  drawer.classList.remove('hidden');
  const todos = chatState.todos?.todos || [];
  if (!todos.length) {
    drawer.innerHTML = '<div style="font-size:12px;color:var(--text-tertiary)">当前目标没有活跃 Todo 任务</div>';
    return;
  }
  drawer.innerHTML = `
    <div style="display:flex;flex-direction:column;gap:5px">
      ${todos.map((td) => {
        const badge = td.status === 'completed' ? 'green' : td.status === 'in_progress' ? 'accent' : '';
        return `
          <div style="display:flex;align-items:center;gap:8px;font-size:12px">
            <span class="pill ${badge}">${esc(td.status)}</span>
            <span style="${td.status === 'completed' ? 'text-decoration:line-through;color:var(--text-tertiary)' : ''}">${esc(td.content)}</span>
          </div>`;
      }).join('')}
    </div>`;
}

function renderStream(autoScroll = true) {
  const inner = container?.querySelector('#chat-stream-inner');
  const scroller = container?.querySelector('#chat-stream');
  if (!inner || !scroller) return;

  const wasNearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;
  const merged = mergeHistory(chatState.history);

  if (!merged.length && !chatState.liveMessages.length) {
    const t = getCurrentTargetObj();
    inner.innerHTML = `
      <div class="empty-state" style="padding:64px 20px">
        <div class="agent-avatar" style="width:52px;height:52px;border-radius:14px;font-size:18px">
          ${targetAvatarInner(chatState.currentTarget)}
        </div>
        <div class="empty-state-title">${esc(targetDisplayName(chatState.currentTarget))}</div>
        <div class="empty-state-desc">
          ${t?.cwd ? `<span class="mono" style="font-size:11.5px">${esc(t.cwd)}</span><br/>` : ''}
          直接输入消息开始新会话；支持拖拽/粘贴图片文件，或输入 <code>/</code> 触发快捷命令与 Skills。
        </div>
      </div>`;
    return;
  }

  const avatarHtml = chatState.currentTarget === 'router'
    ? '<img class="msg-assistant-avatar" src="/icons/avatar-64.png?v=20261209" alt="小r" />'
    : chatState.currentTarget === 'xiao3'
      ? '<span class="msg-assistant-avatar" style="background:linear-gradient(135deg,#7c3aed,#db2777);color:#fff;font-weight:700">小3</span>'
      : `<span class="msg-assistant-avatar">${esc(chatState.currentTarget.slice(0, 2).toUpperCase())}</span>`;

  const renderRow = (m, finished = true) => {
    if (m.role === 'user') {
      const txt = (m.blocks || []).filter((b) => b.kind === 'text').map((b) => b.text).join('\n');
      return `
        <div class="msg-row user">
          <div class="msg-bubble-user">${esc(txt)}</div>
        </div>`;
    }
    return `
      <div class="msg-row assistant">
        <div class="msg-assistant-head">
          ${avatarHtml}
          <span>${esc(targetDisplayName(chatState.currentTarget))}</span>
          ${m.ts ? `<span style="font-weight:400;color:var(--text-tertiary);font-size:11px">${formatRelativeTime(m.ts)}</span>` : ''}
        </div>
        <div class="msg-assistant-body">${renderAssistantBlocks(m.blocks || [], finished)}</div>
      </div>`;
  };

  let html = merged.map((m) => renderRow(m, true)).join('');
  if (merged.length && chatState.liveMessages.length) {
    html += '<div class="msg-divider">本次实时对话</div>';
  }
  html += chatState.liveMessages.map((m) => renderRow(m, m.finished !== false)).join('');
  inner.innerHTML = html;

  if (autoScroll && wasNearBottom) {
    scroller.scrollTop = scroller.scrollHeight;
  }
}

function renderComposerBar() {
  // Quick slash chips bar
  const bar = container?.querySelector('#chat-slash-bar');
  if (bar) {
    const quick = getSlashCommands().slice(0, 9);
    bar.innerHTML = quick.map((c) => `
      <button type="button" class="slash-chip" data-quick-cmd="${esc(c.cmd)}" title="${esc(c.desc)}">${esc(c.cmd)}</button>
    `).join('');
    bar.querySelectorAll('[data-quick-cmd]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cmd = btn.getAttribute('data-quick-cmd');
        if (cmd === '/clear') {
          startNewSession();
          return;
        }
        const inp = container.querySelector('#chat-input');
        if (!inp) return;
        inp.value = `${cmd} `;
        inp.focus();
        autoResizeTextarea(inp);
      });
    });
  }

  // Attachment chips
  const chips = container?.querySelector('#chat-attach-chips');
  if (chips) {
    if (!chatState.attachments.length && !chatState.uploading) {
      chips.classList.add('hidden');
      chips.innerHTML = '';
    } else {
      chips.classList.remove('hidden');
      chips.innerHTML = `
        ${chatState.attachments.map((a, idx) => `
          <span class="attach-chip">
            ${a.is_image && a.preview_url ? `<img src="${esc(a.preview_url)}" alt="" style="width:18px;height:18px;border-radius:3px;object-fit:cover" />` : icon('fileText', 12)}
            <span>${esc(a.orig_name || a.name)}</span>
            <span style="opacity:0.7">${esc(formatBytes(a.size))}</span>
            <button type="button" class="icon-btn subtle" data-rm-attach="${idx}" style="width:16px;height:16px">${icon('x', 11)}</button>
          </span>
        `).join('')}
        ${chatState.uploading ? '<span class="pill"><span class="spinner" style="width:11px;height:11px"></span> 上传中…</span>' : ''}`;
      chips.querySelectorAll('[data-rm-attach]').forEach((b) => {
        b.addEventListener('click', () => {
          chatState.attachments.splice(Number(b.getAttribute('data-rm-attach')), 1);
          renderComposerBar();
        });
      });
    }
  }

  // Composer footer (Model / Perm / Effort + stream status)
  const foot = container?.querySelector('#chat-composer-foot');
  const stopBtn = container?.querySelector('#chat-btn-stop');
  const sendBtn = container?.querySelector('#chat-btn-send');
  const inp = container?.querySelector('#chat-input');
  if (stopBtn) {
    stopBtn.classList.toggle('hidden', !chatState.streaming);
    stopBtn.disabled = !chatState.currentJobId;
  }
  if (sendBtn) {
    sendBtn.innerHTML = chatState.streaming && chatState.currentJobId
      ? `${icon('bolt', 14)} 插话`
      : icon('arrowUp', 15);
    sendBtn.title = chatState.streaming ? '向运行中的任务插话 (inject)' : '发送 (Enter)';
  }
  if (inp) {
    inp.placeholder = chatState.streaming
      ? '任务正在运行… 输入内容可实时插话 (inject)，或点击右侧红色按钮停止'
      : `对 ${targetDisplayName(chatState.currentTarget)} 说点什么… Enter 发送，Shift+Enter 换行，输入 / 调出斜杠命令`;
  }

  if (foot) {
    const cfg = chatState.config || {};
    const curModel = chatState.model || cfg.model || '';
    const models = Array.from(new Set([
      curModel,
      'claude-opus-4-6',
      'claude-sonnet-4-6',
      'claude-haiku-4-5',
      'gpt-5.4',
    ].filter(Boolean)));

    foot.innerHTML = `
      <div class="composer-foot-left">
        <select class="select select-sm" id="chat-sel-model" style="width:auto;max-width:170px" title="当前目标模型">
          <option value="">默认模型</option>
          ${models.map((m) => `<option value="${esc(m)}" ${m === curModel ? 'selected' : ''}>${esc(m)}</option>`).join('')}
        </select>
        ${cfg.kind === 'claude' ? `
          <select class="select select-sm" id="chat-sel-perm" style="width:auto" title="权限档位">
            ${['bypassPermissions', 'acceptEdits', 'default', 'plan'].map((p) => `<option value="${p}" ${(cfg.perm || 'bypassPermissions') === p ? 'selected' : ''}>${p}</option>`).join('')}
          </select>
          <select class="select select-sm" id="chat-sel-effort" style="width:auto" title="推理强度">
            <option value="">默认推理</option>
            ${['low', 'medium', 'high', 'max'].map((ef) => `<option value="${ef}" ${cfg.effort === ef ? 'selected' : ''}>effort: ${ef}</option>`).join('')}
          </select>` : ''}
      </div>
      <div style="display:flex;align-items:center;gap:8px">
        ${chatState.streaming ? '<span style="color:var(--accent);display:inline-flex;align-items:center;gap:5px"><span class="spinner" style="width:11px;height:11px"></span> 实时流式输出中</span>' : ''}
        ${chatState.currentSid ? `<span class="mono" style="opacity:0.65" title="Session ID">${esc(chatState.currentSid.slice(0, 8))}</span>` : '<span>新会话</span>'}
      </div>`;

    foot.querySelector('#chat-sel-model')?.addEventListener('change', async (e) => {
      const target = chatState.currentTarget;
      const model = e.target.value;
      const previousModel = chatState.model;
      const previousDefault = cfg.model;
      chatState.model = model;
      cfg.model = model;
      try {
        await api.patchTargetConfig(target, { model });
      } catch (err) {
        showToast(err.message, 'error');
        if (chatState.currentTarget === target && chatState.model === model) {
          cfg.model = previousDefault;
          chatState.model = previousModel;
          renderComposerBar();
        }
      }
    });
    foot.querySelector('#chat-sel-perm')?.addEventListener('change', async (e) => {
      try {
        await api.patchTargetConfig(chatState.currentTarget, { perm: e.target.value });
        if (chatState.config) chatState.config.perm = e.target.value;
        showToast(`权限档位已切换为 ${e.target.value}`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
    foot.querySelector('#chat-sel-effort')?.addEventListener('change', async (e) => {
      try {
        await api.patchTargetConfig(chatState.currentTarget, { effort: e.target.value });
        if (chatState.config) chatState.config.effort = e.target.value;
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }
}

function renderSlashPopover() {
  const pop = container?.querySelector('#chat-slash-popover');
  const inp = container?.querySelector('#chat-input');
  if (!pop || !inp) return;
  if (!chatState.slashOpen) {
    pop.classList.add('hidden');
    return;
  }
  const items = getFilteredSlash(inp.value);
  if (!items.length) {
    pop.classList.remove('hidden');
    pop.innerHTML = '<div style="padding:10px;font-size:12px;color:var(--text-tertiary)">没有匹配的斜杠命令</div>';
    return;
  }
  chatState.slashIdx = Math.min(chatState.slashIdx, items.length - 1);
  pop.classList.remove('hidden');
  pop.innerHTML = items.map((it, idx) => `
    <button type="button" class="slash-option ${idx === chatState.slashIdx ? 'selected' : ''}" data-pick-slash="${esc(it.cmd)}">
      <span class="slash-option-cmd">${esc(it.cmd)}</span>
      <span class="slash-option-desc">${esc(it.desc)}</span>
      <span class="pill ${it.kind === 'skill' ? 'accent' : it.kind === 'app' ? 'purple' : ''}" style="font-size:10px">${esc(it.kind)}</span>
    </button>
  `).join('');

  pop.querySelectorAll('[data-pick-slash]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cmd = btn.getAttribute('data-pick-slash');
      chatState.slashOpen = false;
      renderSlashPopover();
      if (cmd === '/clear') {
        inp.value = '';
        startNewSession();
        return;
      }
      inp.value = `${cmd} `;
      inp.focus();
      autoResizeTextarea(inp);
    });
  });
}

function renderAllPanes() {
  renderTargetsPane();
  renderSessionsPane();
  renderChatHeader();
  renderTodosDrawer();
  renderStream(false);
  renderComposerBar();
}

function syncMobilePanes() {
  const tc = container?.querySelector('#chat-targets-col');
  const sc = container?.querySelector('#chat-sessions-col');
  tc?.classList.toggle('mobile-show', chatState.mobilePane === 'targets');
  sc?.classList.toggle('mobile-show', chatState.mobilePane === 'sessions');
}

function autoResizeTextarea(ta) {
  ta.style.height = 'auto';
  ta.style.height = Math.min(150, Math.max(24, ta.scrollHeight)) + 'px';
}

function bindStaticEvents() {
  container.querySelector('#chat-refresh-targets')?.addEventListener('click', () => refreshTargets(true));
  container.querySelector('#chat-new-session')?.addEventListener('click', () => startNewSession());

  const searchInp = container.querySelector('#chat-session-search');
  searchInp?.addEventListener('input', () => {
    chatState.sessionSearch = searchInp.value;
    renderSessionsPane();
  });

  // File picker upload
  const fileInput = container.querySelector('#chat-file-input');
  container.querySelector('#chat-btn-attach')?.addEventListener('click', () => fileInput?.click());
  fileInput?.addEventListener('change', async () => {
    if (fileInput.files?.length) {
      await handleUpload(Array.from(fileInput.files));
      fileInput.value = '';
    }
  });

  // Drag & Drop upload on main chat column
  const mainCol = container.querySelector('#chat-main-col');
  const overlay = container.querySelector('#chat-drop-overlay');
  let dragDepth = 0;
  mainCol?.addEventListener('dragenter', (e) => {
    e.preventDefault();
    dragDepth++;
    overlay?.classList.remove('hidden');
  });
  mainCol?.addEventListener('dragover', (e) => e.preventDefault());
  mainCol?.addEventListener('dragleave', (e) => {
    e.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) overlay?.classList.add('hidden');
  });
  mainCol?.addEventListener('drop', async (e) => {
    e.preventDefault();
    dragDepth = 0;
    overlay?.classList.add('hidden');
    const files = Array.from(e.dataTransfer?.files || []);
    if (files.length) await handleUpload(files);
  });

  // Input events: IME-safe Enter, paste image, slash autocomplete
  const inp = container.querySelector('#chat-input');
  inp?.addEventListener('input', () => {
    autoResizeTextarea(inp);
    const val = inp.value;
    chatState.slashOpen = val.startsWith('/') && !val.includes('\n') && !val.includes(' ');
    chatState.slashIdx = 0;
    renderSlashPopover();
  });

  inp?.addEventListener('paste', async (e) => {
    const items = Array.from(e.clipboardData?.items || []);
    const files = items
      .filter((it) => it.kind === 'file')
      .map((it) => it.getAsFile())
      .filter(Boolean);
    if (files.length) {
      e.preventDefault();
      await handleUpload(files);
    }
  });

  inp?.addEventListener('keydown', (e) => {
    // 严格防止中文输入法候选词上屏误触发送
    if (e.isComposing || e.keyCode === 229) return;

    if (chatState.slashOpen) {
      const items = getFilteredSlash(inp.value);
      if (e.key === 'ArrowDown' && items.length) {
        e.preventDefault();
        chatState.slashIdx = (chatState.slashIdx + 1) % items.length;
        renderSlashPopover();
        return;
      }
      if (e.key === 'ArrowUp' && items.length) {
        e.preventDefault();
        chatState.slashIdx = (chatState.slashIdx - 1 + items.length) % items.length;
        renderSlashPopover();
        return;
      }
      if ((e.key === 'Tab' || e.key === 'Enter') && items.length) {
        e.preventDefault();
        const picked = items[chatState.slashIdx]?.cmd;
        chatState.slashOpen = false;
        renderSlashPopover();
        if (picked === '/clear') {
          inp.value = '';
          startNewSession();
        } else if (picked) {
          inp.value = `${picked} `;
          autoResizeTextarea(inp);
        }
        return;
      }
      if (e.key === 'Escape') {
        chatState.slashOpen = false;
        renderSlashPopover();
        return;
      }
    }

    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  });

  container.querySelector('#chat-btn-send')?.addEventListener('click', handleSend);
  container.querySelector('#chat-btn-stop')?.addEventListener('click', handleStop);
}

async function handleUpload(files) {
  if (!files.length) return;
  chatState.uploading = true;
  renderComposerBar();
  try {
    const res = await api.uploadFiles(files);
    const uploaded = res.files || [];
    chatState.attachments.push(...uploaded);
    showToast(`已上传 ${uploaded.length} 个附件`, 'success');
  } catch (err) {
    showToast(`上传失败：${err.message}`, 'error');
  } finally {
    chatState.uploading = false;
    renderComposerBar();
  }
}

async function toggleTargetSchedule(name, wantRunning) {
  chatState.togglingSched.add(name);
  renderTargetsPane();
  try {
    const action = wantRunning ? 'resume' : 'pause';
    const res = await api.setSchedule(name, action, wantRunning ? '' : 'Web 工作台手动暂停自动调度');
    const t = chatState.targets.find((x) => x.name === name);
    if (t) {
      t.paused = res.paused;
      t.pause_note = res.pause_note || '';
    }
    showToast(`${name} 自动调度已${res.paused ? '暂停 (PAUSE)' : '恢复运行'}`, 'success');
  } catch (err) {
    showToast(`切换 PAUSE 失败：${err.message}`, 'error');
  } finally {
    chatState.togglingSched.delete(name);
    renderTargetsPane();
    renderChatHeader();
  }
}

function startNewSession() {
  viewRevision++;
  detachStream();
  chatState.currentSid = null;
  chatState.history = [];
  chatState.liveMessages = [];
  chatState.tokens = 0;
  chatState.percent = 0;
  renderSessionsPane();
  renderChatHeader();
  renderStream(false);
  renderComposerBar();
  container?.querySelector('#chat-input')?.focus();
}

async function selectTarget(name) {
  if (chatState.streaming && chatState.currentTarget === name) return;
  const revision = ++viewRevision;
  detachStream();
  chatState.sessions = [];
  chatState.config = null;
  chatState.commands = null;
  chatState.todos = null;
  chatState.model = '';
  chatState.currentTarget = name;
  chatState.currentSid = null;
  chatState.history = [];
  chatState.liveMessages = [];
  chatState.tokens = 0;
  chatState.percent = 0;
  renderAllPanes();

  try {
    const ov = await api.getTargetOverview(name);
    if (chatState.currentTarget !== name) return;
    chatState.sessions = ov.sessions || [];
    chatState.commands = ov.commands || null;
    chatState.todos = ov.todos || { todos: [] };
    chatState.config = ov.config || null;
    chatState.model = ov.config?.model || '';
    chatState.jobs = ov.jobs || [];
    updateRunningSids(chatState.jobs);

    renderAllPanes();
    // Auto-select latest session if available
    if (viewRevision === revision && chatState.sessions.length) {
      await loadSessionTranscript(chatState.sessions[0].id);
    }
  } catch (err) {
    showToast(`加载目标 ${name} 失败：${err.message}`, 'error');
  }
}

function updateRunningSids(jobs) {
  const s = new Set();
  for (const j of jobs || []) {
    if (j.state === 'running') {
      const id = j.sid || j.resume;
      if (id) s.add(id);
    }
  }
  if (chatState.streaming && chatState.currentSid) s.add(chatState.currentSid);
  chatState.runningSids = s;
}

async function loadSessionTranscript(sid) {
  if (!sid || (chatState.streaming && chatState.currentSid === sid)) return;
  const revision = ++viewRevision;
  detachStream();
  chatState.history = [];
  chatState.tokens = 0;
  chatState.percent = 0;
  chatState.currentSid = sid;
  chatState.liveMessages = [];
  renderAllPanes();

  const target = chatState.currentTarget;
  try {
    const tr = await api.getTranscript(target, sid, 500);
    if (viewRevision !== revision || chatState.currentTarget !== target || chatState.currentSid !== sid) return;
    if ((tr.sid ?? tr.id) !== sid) throw new Error('返回的会话 ID 不匹配');
    chatState.history = tr.messages || [];
    chatState.tokens = tr.tokens || 0;
    chatState.percent = tr.percent || 0;
    if (tr.model) chatState.model = tr.model;
    renderChatHeader();
    renderComposerBar();
    renderStream(false);
    // Scroll to bottom when switching sessions
    const scroller = container?.querySelector('#chat-stream');
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  } catch (err) {
    if (viewRevision === revision) showToast(`加载对话历史失败：${err.message}`, 'error');
  }
}

function detachStream() {
  chatState.abortController?.abort();
  chatState.abortController = null;
  chatState.streaming = false;
  chatState.currentJobId = null;
}

async function handleStop() {
  const jobId = chatState.currentJobId;
  if (!jobId) return;
  try {
    await api.cancelJob(jobId);
    showToast('已请求取消当前任务', 'info');
  } catch (err) {
    showToast(`取消任务失败：${err.message}`, 'error');
  }
}

async function handleSend() {
  const inp = container?.querySelector('#chat-input');
  if (!inp) return;
  const text = inp.value.trim();
  if (!text && !chatState.attachments.length) return;

  if (text === '/clear') {
    inp.value = '';
    autoResizeTextarea(inp);
    startNewSession();
    return;
  }

  // Steering / inject if currently streaming
  if (chatState.streaming && chatState.currentJobId) {
    inp.value = '';
    autoResizeTextarea(inp);
    const controller = chatState.abortController;
    try {
      await api.injectJob(chatState.currentJobId, text);
      if (controller.signal.aborted) return;
      chatState.liveMessages.push({
        role: 'user',
        blocks: [{ kind: 'text', text: `[插话] ${text}` }],
        finished: true,
      });
      renderStream(true);
      showToast('已发送运行中插话', 'success');
    } catch (err) {
      showToast(`插话失败：${err.message}`, 'error');
      inp.value = text;
    }
    return;
  }

  if (chatState.streaming) return; // The start request has not returned its job ID yet.
  viewRevision++;
  const images = chatState.attachments.map((a) => a.path);
  const attachNames = chatState.attachments.map((a) => a.orig_name || a.name);
  inp.value = '';
  autoResizeTextarea(inp);
  chatState.attachments = [];
  chatState.slashOpen = false;
  renderSlashPopover();

  const userDisplayText = [
    text,
    attachNames.length ? `[附件: ${attachNames.join(', ')}]` : '',
  ].filter(Boolean).join('\n');

  chatState.liveMessages.push({
    role: 'user',
    blocks: [{ kind: 'text', text: userDisplayText }],
    finished: true,
  });

  const assistantMsg = {
    role: 'assistant',
    blocks: [],
    finished: false,
  };
  chatState.liveMessages.push(assistantMsg);
  chatState.streaming = true;
  chatState.currentJobId = null;
  const controller = new AbortController();
  chatState.abortController = controller;

  renderComposerBar();
  renderStream(true);
  const scroller = container?.querySelector('#chat-stream');
  if (scroller) scroller.scrollTop = scroller.scrollHeight;

  const target = chatState.currentTarget;
  const payload = {
    prompt: text || '请查看我上传的附件。',
    resume: chatState.currentSid || '',
    model: chatState.model || undefined,
    images: images.length ? images : undefined,
    perm: chatState.config?.perm || undefined,
    effort: chatState.config?.effort || undefined,
  };

  try {
    await api.sendChatSSE(target, payload, {
      signal: controller.signal,
      onEvent: (eventName, data) => {
        if (controller.signal.aborted || !data || typeof data !== 'object') return;
        if (eventName === 'job') {
          chatState.currentJobId = data.job_id || null;
          renderComposerBar();
        } else if (eventName === 'meta') {
          if (data.session_id) chatState.currentSid = data.session_id;
          if (data.tokens) chatState.tokens = data.tokens;
          if (data.percent != null) chatState.percent = data.percent;
          if (data.model) chatState.model = data.model;
          renderChatHeader();
          renderComposerBar();
        } else if (eventName === 'delta') {
          applyDeltaBlock(assistantMsg, data);
          renderStream(true);
        } else if (eventName === 'error') {
          assistantMsg.blocks.push({ kind: 'error', text: data.error || '读取任务事件失败' });
          renderStream(true);
        } else if (eventName === 'done') {
          if (data.session_id) chatState.currentSid = data.session_id;
          if (data.state === 'failed' && data.error) {
            assistantMsg.blocks.push({ kind: 'error', text: data.error });
          }
          assistantMsg.finished = true;
          chatState.streaming = false;
          chatState.currentJobId = null;
          renderComposerBar();
          renderStream(true);
        }
      },
    });
  } catch (err) {
    if (!controller.signal.aborted && err.name !== 'AbortError') {
      assistantMsg.blocks.push({ kind: 'error', text: err.message || '流式连接中断' });
      showToast(`发送失败：${err.message}`, 'error');
    }
  } finally {
    assistantMsg.finished = true;
    if (chatState.abortController === controller) {
      chatState.streaming = false;
      chatState.currentJobId = null;
      chatState.abortController = null;
      renderComposerBar();
      renderStream(true);
      refreshAfterTurn(target);
    }
  }
}

function applyDeltaBlock(msg, delta) {
  const kind = delta.kind || 'text';
  const text = delta.text || '';
  if (kind === 'text' || kind === 'thinking') {
    // Claude streams indexed partial blocks, then confirms them in an assistant message.
    const matches = (b) => b.partial && b.kind === kind
      && (!delta.message_id || !b.messageId || b.messageId === delta.message_id);
    if (delta.complete) {
      // Some runners emit a separate one-element confirmation for each block.
      const partial = msg.blocks.find((b) => matches(b) && b.text === text)
        || msg.blocks.find((b) => matches(b) && b.blockIndex === delta.block_index);
      if (partial) {
        partial.text = text;
        partial.partial = false;
        return;
      }
    } else if (delta.append) {
      const last = msg.blocks[msg.blocks.length - 1];
      const partial = delta.block_index != null
        ? msg.blocks.find((b) => matches(b) && b.blockIndex === delta.block_index)
        : last && matches(last) && last;
      if (partial) {
        partial.text += text;
        return;
      }
    }
  }
  msg.blocks.push({
    kind,
    text,
    partial: !!delta.append,
    messageId: delta.message_id,
    blockIndex: delta.block_index,
    name: delta.name || undefined,
    error: !!delta.error,
    todos: delta.todos || undefined,
  });
}

async function refreshAfterTurn(target) {
  try {
    const [tRes, sRes] = await Promise.all([api.getTargets(), api.getSessions(target)]);
    chatState.targets = tRes.targets || chatState.targets;
    if (chatState.currentTarget === target) {
      chatState.sessions = sRes.sessions || chatState.sessions;
    }
    renderTargetsPane();
    renderSessionsPane();
  } catch {}
}

async function refreshTargets(toastOnErr = false) {
  try {
    const res = await api.getTargets();
    const list = res.targets || [];
    // Preserve optimistic toggle states
    for (const item of list) {
      if (chatState.togglingSched.has(item.name)) {
        const prev = chatState.targets.find((x) => x.name === item.name);
        if (prev) {
          item.paused = prev.paused;
          item.pause_note = prev.pause_note;
        }
      }
    }
    chatState.targets = list;
    state.targets = list;
    const runningCount = list.filter((t) => t.running).length;
    setBadge('chat', runningCount > 0 ? 1 : null, 'dot');
    if (list.length && !list.some((t) => t.name === chatState.currentTarget)) {
      chatState.currentTarget = list[0].name;
    }
    renderTargetsPane();
    renderChatHeader();
  } catch (err) {
    if (toastOnErr) showToast(`刷新目标失败：${err.message}`, 'error');
  }
}

export function initChat(el) {
  container = el;
  renderShell();
}

export async function onActivateChat() {
  await refreshTargets(false);
  const desired = state.pendingChatTarget;
  if (desired) {
    state.pendingChatTarget = null;
    await selectTarget(desired);
  } else if (!chatState.sessions.length && chatState.targets.length) {
    await selectTarget(chatState.currentTarget);
  }

  if (state.pendingChatDraft) {
    const draft = state.pendingChatDraft;
    state.pendingChatDraft = null;
    const inp = container?.querySelector('#chat-input');
    if (inp) {
      inp.value = draft;
      inp.focus();
      inp.setSelectionRange(draft.length, draft.length);
      autoResizeTextarea(inp);
    }
  }

  if (!pollTimer) {
    pollTimer = setInterval(() => {
      if (state.activeTab === 'chat' && !document.hidden) {
        refreshTargets(false);
      }
    }, 10000);
  }
}
