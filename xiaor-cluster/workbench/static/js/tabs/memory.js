import { api } from '../api.js';
import { icon } from '../icons.js';
import { state, setBadge } from '../state.js';
import {
  esc,
  renderMarkdown,
  renderDiffLines,
  formatRelativeTime,
  debounce,
  showToast,
  openModal,
} from '../utils.js';

let container = null;

const memState = {
  view: 'files', // 'files' | 'conflicts' | 'trash'
  status: null,
  files: [],
  conflicts: [],
  trash: [],
  selectedFile: null,
  selectedFileRaw: null,
  selectedConflict: null,
  fileMode: 'cards', // 'cards' | 'raw'
  search: '',
  editingEntryId: null,
  syncing: false,
  conflictSubView: 'diff', // 'diff' | 'current' | 'remote' | 'custom'
  customMergeText: '',
};

const TYPE_LABELS = {
  index: '索引与总纲',
  user: '个人画像与规则',
  feedback: '协作与行为规范',
  project: '项目与任务进展',
  reference: '参考与外部索引',
  decision: '待决与决策记录',
  other: '其他记忆文件',
};

function categorizeFile(f) {
  const t = (f.type || '').toLowerCase();
  if (TYPE_LABELS[t]) return t;
  const n = (f.name || '').toUpperCase();
  if (n === 'MEMORY.MD' || n.includes('REGISTRY')) return 'index';
  if (n.includes('DECISION')) return 'decision';
  if (n.startsWith('USER')) return 'user';
  if (n.startsWith('FEEDBACK')) return 'feedback';
  if (n.startsWith('PROJECT')) return 'project';
  if (n.startsWith('REF')) return 'reference';
  return 'other';
}

function getSelectedFileObj() {
  return memState.files.find((f) => f.name === memState.selectedFile) || null;
}

function renderShell() {
  const conflictCount = memState.conflicts.length;
  const trashCount = memState.status?.trash_count ?? memState.trash.length;
  setBadge('memory', conflictCount > 0 ? conflictCount : null, 'warn');

  const st = memState.status;
  const syncMeta = st?.available
    ? `${st.head ? `@${st.head}` : ''} · ${st.last_state || 'synced'} · ${formatRelativeTime(st.last_sync_str)}`
    : '共享记忆中心';

  container.innerHTML = `
    <div class="page-header">
      <div class="page-header-left">
        <h1 class="page-title">
          共享记忆中心
          ${st?.available ? `<span class="pill ${conflictCount ? 'red' : 'green'}">${conflictCount ? `${esc(conflictCount)} 待审冲突` : '同步健康'}</span>` : ''}
        </h1>
        <div class="page-subtitle mono" style="font-size:11.5px">${esc(syncMeta)}</div>
      </div>
      <div class="page-actions">
        <div class="segmented">
          <button type="button" class="seg-btn ${memState.view === 'files' ? 'active' : ''}" data-mem-view="files">
            ${icon('fileText', 13)} 记忆文件 (${esc(memState.files.length)})
          </button>
          <button type="button" class="seg-btn ${memState.view === 'conflicts' ? 'active' : ''}" data-mem-view="conflicts">
            ${icon('alertTriangle', 13)} 待审冲突
            ${conflictCount ? `<span class="pill red" style="padding:0 6px;font-size:10px">${esc(conflictCount)}</span>` : ''}
          </button>
          <button type="button" class="seg-btn ${memState.view === 'trash' ? 'active' : ''}" data-mem-view="trash">
            ${icon('history', 13)} 回收站 ${trashCount ? `(${esc(trashCount)})` : ''}
          </button>
        </div>

        <button type="button" class="btn btn-sm btn-primary" id="mem-btn-sync" ${memState.syncing ? 'disabled' : ''}>
          ${memState.syncing ? '<span class="spinner"></span>' : icon('refresh', 14)} 一键同步
        </button>
      </div>
    </div>

    <div class="split-layout" id="mem-body"></div>`;

  container.querySelectorAll('[data-mem-view]').forEach((btn) => {
    btn.addEventListener('click', () => {
      memState.view = btn.getAttribute('data-mem-view');
      if (memState.view === 'trash') loadTrash();
      else if (memState.view === 'conflicts') loadConflicts();
      else renderBody();
      renderShell();
    });
  });

  container.querySelector('#mem-btn-sync')?.addEventListener('click', handleSync);
  renderBody();
}

function renderBody() {
  const body = container?.querySelector('#mem-body');
  if (!body) return;
  if (memState.view === 'conflicts') {
    renderConflictsView(body);
  } else if (memState.view === 'trash') {
    renderTrashView(body);
  } else {
    renderFilesView(body);
  }
}

function renderFilesView(body) {
  // Group files by category
  const groups = new Map();
  for (const f of memState.files) {
    const cat = categorizeFile(f);
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(f);
  }
  const catOrder = ['index', 'decision', 'user', 'feedback', 'project', 'reference', 'other'];

  const curFile = getSelectedFileObj();

  body.innerHTML = `
    <aside class="split-sidebar">
      <div style="padding:10px 10px 6px;display:flex;gap:6px">
        <div class="search-wrap" style="flex:1">
          <span class="search-icon">${icon('search', 13)}</span>
          <input type="text" class="input input-sm" id="mem-search-input" placeholder="全文搜索记忆条目…" value="${esc(memState.search)}" />
        </div>
        <button type="button" class="icon-btn bordered" id="mem-btn-new-file" title="新建记忆文件">${icon('plus', 14)}</button>
      </div>
      <div class="pane-scroll" id="mem-file-list">
        ${memState.files.length === 0 ? '<div class="empty-state" style="padding:24px 10px"><div class="empty-state-desc">没有匹配的记忆文件</div></div>' : ''}
        ${catOrder.filter((c) => groups.has(c)).map((cat) => `
          <div class="list-group-label">
            <span>${esc(TYPE_LABELS[cat] || cat)}</span>
            <span>${groups.get(cat).length}</span>
          </div>
          ${groups.get(cat).map((f) => `
            <div class="mem-file-item ${f.name === memState.selectedFile ? 'active' : ''}" data-select-file="${esc(f.name)}">
              <div style="min-width:0;flex:1">
                <div class="mem-file-name" title="${esc(f.name)}">${esc(f.name)}</div>
                ${f.description ? `<div style="font-size:11px;color:var(--text-tertiary);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(f.description)}</div>` : ''}
              </div>
              <span class="pill" style="font-size:10.5px">${esc(f.entry_count ?? (f.entries?.length || 0))}</span>
            </div>
          `).join('')}
        `).join('')}
      </div>
    </aside>

    <div class="split-main">
      ${curFile ? renderSelectedFilePane(curFile) : `
        <div class="empty-state" style="height:100%">
          <div class="empty-state-icon">${icon('brain', 22)}</div>
          <div class="empty-state-title">选择一个记忆文件开始审阅</div>
          <div class="empty-state-desc">左侧按分类列出 ai-memory.git 中的全部记忆文档，支持按条卡片化编辑、全文搜索与回收站恢复。</div>
        </div>`}
    </div>`;

  // Bind search
  const searchInp = body.querySelector('#mem-search-input');
  searchInp?.addEventListener('input', debounce(async () => {
    memState.search = searchInp.value.trim();
    await loadFiles(memState.search);
  }, 260));

  body.querySelector('#mem-btn-new-file')?.addEventListener('click', openNewFileModal);

  body.querySelectorAll('[data-select-file]').forEach((el) => {
    el.addEventListener('click', async () => {
      const name = el.getAttribute('data-select-file');
      memState.selectedFile = name;
      memState.editingEntryId = null;
      memState.selectedFileRaw = null;
      if (memState.fileMode === 'raw') {
        await loadSingleFile(name);
      } else {
        renderBody();
      }
    });
  });

  bindFilePaneEvents(body, curFile);
}

function renderSelectedFilePane(f) {
  const entries = f.entries || [];
  return `
    <div class="pane-header" style="height:auto;padding:10px 16px;flex-wrap:wrap">
      <div style="min-width:0">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="mono" style="font-weight:650;font-size:14px">${esc(f.name)}</span>
          <span class="pill">${esc(entries.length)} 条</span>
          ${f.type ? `<span class="pill accent">${esc(f.type)}</span>` : ''}
          ${f.mtime ? `<span style="font-size:11.5px;color:var(--text-tertiary)">更新于 ${formatRelativeTime(f.mtime)}</span>` : ''}
        </div>
        ${f.description ? `<div style="font-size:12px;color:var(--text-tertiary);margin-top:2px">${esc(f.description)}</div>` : ''}
      </div>
      <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">
        <div class="segmented">
          <button type="button" class="seg-btn ${memState.fileMode === 'cards' ? 'active' : ''}" data-file-mode="cards">卡片条目</button>
          <button type="button" class="seg-btn ${memState.fileMode === 'raw' ? 'active' : ''}" data-file-mode="raw">Markdown 原文</button>
        </div>
        <button type="button" class="btn btn-sm btn-primary" id="mem-btn-add-entry">${icon('plus', 13)} 新增条目</button>
        ${f.name !== 'MEMORY.md' ? `<button type="button" class="btn btn-sm btn-danger" id="mem-btn-del-file" title="软删除此文件（可从回收站恢复）">${icon('trash', 13)}</button>` : ''}
      </div>
    </div>

    <div class="pane-scroll" style="padding:14px 18px">
      ${memState.fileMode === 'raw' ? renderRawEditor(f) : renderEntryCards(f, entries)}
    </div>`;
}

function renderEntryCards(f, entries) {
  if (!entries.length) {
    return `
      <div class="empty-state" style="padding:48px 16px">
        <div class="empty-state-title">此文件暂无解析条目</div>
        <div class="empty-state-desc">可点击右上角「新增条目」，或切换至「Markdown 原文」查看编辑。</div>
      </div>`;
  }

  return `<div style="display:flex;flex-direction:column;gap:10px;max-width:920px">
    ${entries.map((e) => {
      const isEditing = memState.editingEntryId === e.id;
      return `
        <div class="mem-entry-card" data-entry-id="${esc(e.id)}">
          <div class="mem-entry-head">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              ${e.date ? `<span class="pill accent mono">${esc(e.date)}${e.approx ? ' ~' : ''}</span>` : '<span class="pill">无日期</span>'}
              ${e.line != null ? `<span class="mono" style="font-size:11px;color:var(--text-tertiary)">L${esc(e.line)}</span>` : ''}
            </div>
            <div style="display:flex;align-items:center;gap:4px">
              ${isEditing ? `
                <button type="button" class="btn btn-xs" data-cancel-entry>取消</button>
                <button type="button" class="btn btn-xs btn-primary" data-save-entry="${esc(e.id)}">${icon('save', 12)} 保存</button>
              ` : `
                <button type="button" class="btn btn-ghost btn-xs" data-edit-entry="${esc(e.id)}">${icon('edit', 12)} 编辑</button>
                <button type="button" class="btn btn-ghost btn-xs" data-del-entry="${esc(e.id)}" style="color:var(--red)">${icon('trash', 12)} 删除</button>
              `}
            </div>
          </div>
          ${isEditing
            ? `<textarea class="textarea mono" id="mem-edit-ta" rows="5" style="font-size:12.5px">${esc(e.text)}</textarea>`
            : `<div class="md-body" style="font-size:13px">${renderMarkdown(e.text)}</div>`}
        </div>`;
    }).join('')}
  </div>`;
}

function renderRawEditor(f) {
  if (memState.selectedFileRaw === null) {
    return '<div class="empty-state"><span class="spinner"></span><div>加载文件原文…</div></div>';
  }
  return `
    <div style="display:flex;flex-direction:column;gap:10px;height:100%;max-width:960px">
      <textarea class="textarea mono" id="mem-raw-ta" style="flex:1;min-height:420px;font-size:12.5px">${esc(memState.selectedFileRaw)}</textarea>
      <div style="display:flex;justify-content:flex-end;gap:8px">
        <button type="button" class="btn btn-sm" id="mem-raw-reload">重新读取</button>
        <button type="button" class="btn btn-sm btn-primary" id="mem-raw-save">${icon('save', 14)} 保存整文件</button>
      </div>
    </div>`;
}

function bindFilePaneEvents(body, curFile) {
  if (!curFile) return;

  body.querySelectorAll('[data-file-mode]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      memState.fileMode = btn.getAttribute('data-file-mode');
      if (memState.fileMode === 'raw') {
        await loadSingleFile(curFile.name);
      } else {
        renderBody();
      }
    });
  });

  body.querySelector('#mem-btn-add-entry')?.addEventListener('click', () => {
    openModal({
      title: `新增条目 → ${curFile.name}`,
      confirmText: '添加到记忆',
      bodyHtml: `
        <div class="form-field">
          <label class="form-label">记忆内容（支持 Markdown）</label>
          <textarea class="textarea" id="mem-new-entry-ta" rows="5" placeholder="例如：完成了 M3 Web 工作台 6 页签前端联调"></textarea>
        </div>
        <label style="display:flex;align-items:center;gap:8px;font-size:12.5px;cursor:pointer">
          <input type="checkbox" id="mem-new-autodate" checked />
          自动补充今日日期前缀（- YYYY-MM-DD）
        </label>`,
      onMount: (root) => root.querySelector('#mem-new-entry-ta')?.focus(),
      onConfirm: async (root) => {
        const text = root.querySelector('#mem-new-entry-ta').value.trim();
        const autoDate = root.querySelector('#mem-new-autodate').checked;
        if (!text) {
          showToast('内容不能为空', 'warn');
          return false;
        }
        await api.addMemoryEntry(curFile.name, text, autoDate);
        showToast('记忆条目已添加', 'success');
        await loadFiles(memState.search);
      },
    });
  });

  body.querySelector('#mem-btn-del-file')?.addEventListener('click', () => {
    openModal({
      title: `软删除文件 ${curFile.name}`,
      confirmText: '移入回收站',
      danger: true,
      bodyHtml: `<div style="font-size:13px">文件 <b>${esc(curFile.name)}</b> 将从索引移除并归入回收站，可随时在「回收站」一键恢复。</div>`,
      onConfirm: async () => {
        await api.deleteMemoryFile(curFile.name);
        showToast(`已软删除 ${curFile.name}`, 'success');
        memState.selectedFile = null;
        await loadAll();
      },
    });
  });

  body.querySelectorAll('[data-edit-entry]').forEach((btn) => {
    btn.addEventListener('click', () => {
      memState.editingEntryId = btn.getAttribute('data-edit-entry');
      renderBody();
      body.querySelector('#mem-edit-ta')?.focus();
    });
  });

  body.querySelectorAll('[data-cancel-entry]').forEach((btn) => {
    btn.addEventListener('click', () => {
      memState.editingEntryId = null;
      renderBody();
    });
  });

  body.querySelectorAll('[data-save-entry]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const entryId = btn.getAttribute('data-save-entry');
      const text = body.querySelector('#mem-edit-ta')?.value;
      if (!text || !text.trim()) {
        showToast('条目内容不能为空', 'warn');
        return;
      }
      btn.disabled = true;
      try {
        await api.updateMemoryEntry(curFile.name, entryId, text);
        memState.editingEntryId = null;
        showToast('条目已更新（旧版本已保留在回收站）', 'success');
        await loadFiles(memState.search);
      } catch (err) {
        showToast(err.message, 'error');
        btn.disabled = false;
      }
    });
  });

  body.querySelectorAll('[data-del-entry]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const entryId = btn.getAttribute('data-del-entry');
      openModal({
        title: '删除这条记忆？',
        confirmText: '软删除',
        danger: true,
        bodyHtml: '<div style="font-size:13px">该条目将被移入回收站，可随时一键恢复。</div>',
        onConfirm: async () => {
          await api.deleteMemoryEntry(curFile.name, entryId);
          showToast('已删除并归入回收站', 'success');
          await loadFiles(memState.search);
        },
      });
    });
  });

  body.querySelector('#mem-raw-reload')?.addEventListener('click', () => loadSingleFile(curFile.name));
  body.querySelector('#mem-raw-save')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const content = body.querySelector('#mem-raw-ta')?.value ?? '';
    btn.disabled = true;
    try {
      await api.saveMemoryFile(curFile.name, content);
      memState.selectedFileRaw = content;
      showToast(`${curFile.name} 已保存`, 'success');
      await loadFiles(memState.search);
    } catch (err) {
      showToast(err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  });
}

function openNewFileModal() {
  openModal({
    title: '新建共享记忆文件',
    confirmText: '创建',
    bodyHtml: `
      <div class="form-field">
        <label class="form-label">文件名（须以 .md 结尾）</label>
        <input type="text" class="input mono" id="mem-nf-name" placeholder="project_example.md" />
      </div>
      <div class="form-field">
        <label class="form-label">初始内容</label>
        <textarea class="textarea mono" id="mem-nf-content" rows="6" placeholder="---\nname: 示例主题\ndescription: 简短描述\ntype: project\n---\n\n- 2026-12-08 初始记录"></textarea>
      </div>`,
    onMount: (root) => root.querySelector('#mem-nf-name')?.focus(),
    onConfirm: async (root) => {
      let name = root.querySelector('#mem-nf-name').value.trim();
      const content = root.querySelector('#mem-nf-content').value;
      if (!name) { showToast('请输入文件名', 'warn'); return false; }
      if (!name.endsWith('.md')) name += '.md';
      await api.saveMemoryFile(name, content);
      memState.selectedFile = name;
      showToast(`已创建 ${name}`, 'success');
      await loadFiles(memState.search);
    },
  });
}

function renderConflictsView(body) {
  if (!memState.conflicts.length) {
    body.innerHTML = `
      <div class="split-main">
        <div class="empty-state" style="height:100%">
          <div class="empty-state-icon" style="background:var(--green-soft);color:var(--green-text)">${icon('check', 22)}</div>
          <div class="empty-state-title">没有待审的 mem-sync 冲突</div>
          <div class="empty-state-desc">所有节点的共享记忆已干净收敛，零未处理冲突快照。</div>
        </div>
      </div>`;
    return;
  }

  if (!memState.selectedConflict || !memState.conflicts.some((c) => c.filename === memState.selectedConflict)) {
    memState.selectedConflict = memState.conflicts[0].filename;
    const first = memState.conflicts[0];
    memState.customMergeText = first.current_content || first.content || '';
  }

  const cur = memState.conflicts.find((c) => c.filename === memState.selectedConflict);

  body.innerHTML = `
    <aside class="split-sidebar">
      <div class="pane-header">
        <div class="pane-title">${icon('alertTriangle', 14)} 待审冲突 (${esc(memState.conflicts.length)})</div>
      </div>
      <div class="pane-scroll">
        ${memState.conflicts.map((c) => `
          <div class="mem-file-item ${c.filename === cur.filename ? 'active' : ''}" data-pick-conflict="${esc(c.filename)}">
            <div style="min-width:0;flex:1">
              <div class="mem-file-name">${esc(c.target_file || c.filename)}</div>
              <div style="font-size:11px;color:var(--text-tertiary)">${esc(c.node || 'unknown')} · ${formatRelativeTime(c.occurred_at)}</div>
            </div>
            <span class="pill red">${esc(c.conflict_type || '冲突')}</span>
          </div>
        `).join('')}
      </div>
    </aside>

    <div class="split-main">
      <div class="pane-header" style="height:auto;padding:12px 16px;flex-wrap:wrap">
        <div>
          <div style="font-weight:650;font-size:14px;display:flex;align-items:center;gap:8px">
            <span class="mono">${esc(cur.target_file || cur.filename)}</span>
            <span class="pill red">${esc(cur.conflict_type || 'UU')}</span>
            ${cur.node ? `<span class="pill">来源节点：${esc(cur.node)}</span>` : ''}
          </div>
          <div class="mono" style="font-size:11px;color:var(--text-tertiary);margin-top:2px">
            快照：${esc(cur.filename)} ${cur.winner ? `· 胜出策略：${esc(cur.winner)}` : ''}
          </div>
        </div>
        <div class="segmented">
          <button type="button" class="seg-btn ${memState.conflictSubView === 'diff' ? 'active' : ''}" data-cview="diff">差异 Diff</button>
          <button type="button" class="seg-btn ${memState.conflictSubView === 'current' ? 'active' : ''}" data-cview="current">当前版本</button>
          <button type="button" class="seg-btn ${memState.conflictSubView === 'remote' ? 'active' : ''}" data-cview="remote">远端/冲突版</button>
          <button type="button" class="seg-btn ${memState.conflictSubView === 'custom' ? 'active' : ''}" data-cview="custom">手动合并</button>
        </div>
      </div>

      <div class="pane-scroll" style="padding:16px 18px;display:flex;flex-direction:column;gap:14px">
        ${memState.conflictSubView === 'diff'
          ? `<div class="diff-box">${renderDiffLines(cur.marked_diff, cur.current_content, cur.remote_content || cur.content)}</div>`
          : memState.conflictSubView === 'current'
            ? `<pre class="diff-box" style="padding:12px;margin:0;white-space:pre-wrap">${esc(cur.current_content || '（当前主文件为空）')}</pre>`
            : memState.conflictSubView === 'remote'
              ? `<pre class="diff-box" style="padding:12px;margin:0;white-space:pre-wrap">${esc(cur.remote_content || cur.content || '（无远端内容）')}</pre>`
              : `<textarea class="textarea mono" id="mem-custom-merge" rows="16" style="font-size:12px">${esc(memState.customMergeText)}</textarea>`}

        <div class="card" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <div style="font-size:12px;color:var(--text-secondary)">解决后将自动归档/清理该冲突快照并执行 <code>mem-sync sync</code>：</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="btn btn-sm" data-resolve="mark_resolved">${icon('check', 13)} 保留当前版（标为已解决）</button>
            <button type="button" class="btn btn-sm btn-danger" data-resolve="apply_remote">采用冲突/远端版覆盖</button>
            ${memState.conflictSubView === 'custom' ? `<button type="button" class="btn btn-sm btn-primary" data-resolve="apply_custom">${icon('save', 13)} 应用手动合并内容</button>` : ''}
          </div>
        </div>
      </div>
    </div>`;

  body.querySelectorAll('[data-pick-conflict]').forEach((el) => {
    el.addEventListener('click', () => {
      memState.selectedConflict = el.getAttribute('data-pick-conflict');
      const found = memState.conflicts.find((c) => c.filename === memState.selectedConflict);
      memState.customMergeText = found?.current_content || found?.content || '';
      renderBody();
    });
  });

  body.querySelectorAll('[data-cview]').forEach((btn) => {
    btn.addEventListener('click', () => {
      memState.conflictSubView = btn.getAttribute('data-cview');
      renderBody();
    });
  });

  const customTa = body.querySelector('#mem-custom-merge');
  customTa?.addEventListener('input', () => {
    memState.customMergeText = customTa.value;
  });

  body.querySelectorAll('[data-resolve]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const action = btn.getAttribute('data-resolve');
      btn.disabled = true;
      try {
        const payload = { action, sync: true };
        if (action === 'apply_custom') {
          payload.custom_content = memState.customMergeText;
        }
        await api.resolveMemoryConflict(cur.filename, payload);
        showToast(`冲突 ${cur.target_file || cur.filename} 已解决并同步`, 'success');
        await loadAll();
      } catch (err) {
        showToast(`解决冲突失败：${err.message}`, 'error');
        btn.disabled = false;
      }
    });
  });
}

function renderTrashView(body) {
  body.innerHTML = `
    <div class="split-main">
      <div class="pane-header" style="padding:0 18px">
        <div class="pane-title">${icon('history', 14)} 软删回收站（可随时恢复）</div>
        <button type="button" class="btn btn-xs" id="mem-trash-refresh">${icon('refresh', 12)} 刷新</button>
      </div>
      <div class="pane-scroll" style="padding:16px 20px">
        ${!memState.trash.length
          ? '<div class="empty-state"><div class="empty-state-title">回收站为空</div><div class="empty-state-desc">编辑或删除记忆条目/文件时，旧版本会自动保存在这里。</div></div>'
          : `<div style="display:flex;flex-direction:column;gap:10px;max-width:920px">
              ${memState.trash.map((r) => `
                <div class="mem-entry-card">
                  <div class="mem-entry-head">
                    <div style="display:flex;align-items:center;gap:8px">
                      <span class="pill">${esc(r.kind || 'entry')}</span>
                      <span class="mono" style="font-weight:600;font-size:12.5px">${esc(r.file || '')}</span>
                      <span style="font-size:11.5px;color:var(--text-tertiary)">${formatRelativeTime(r.deleted_at)}</span>
                    </div>
                    <button type="button" class="btn btn-xs btn-primary" data-restore-trash="${esc(r.id)}">
                      ${icon('rotateCcw', 12)} 恢复
                    </button>
                  </div>
                  <pre style="margin:0;white-space:pre-wrap;font-size:12px;color:var(--text-secondary);max-height:140px;overflow:auto">${esc(r.text || '')}</pre>
                </div>
              `).join('')}
            </div>`}
      </div>
    </div>`;

  body.querySelector('#mem-trash-refresh')?.addEventListener('click', loadTrash);
  body.querySelectorAll('[data-restore-trash]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const id = btn.getAttribute('data-restore-trash');
      btn.disabled = true;
      try {
        await api.restoreMemoryTrash(id);
        showToast('已从回收站恢复', 'success');
        await loadAll();
        await loadTrash();
      } catch (err) {
        showToast(err.message, 'error');
        btn.disabled = false;
      }
    });
  });
}

async function handleSync() {
  memState.syncing = true;
  renderShell();
  try {
    await api.syncMemory();
    showToast('mem-sync 同步成功', 'success');
    await loadAll();
  } catch (err) {
    showToast(`同步失败：${err.message}`, 'error');
  } finally {
    memState.syncing = false;
    renderShell();
  }
}

async function loadFiles(q = '') {
  try {
    const res = await api.getMemoryFiles(q, true);
    memState.files = res.files || [];
    if (!memState.selectedFile && memState.files.length) {
      memState.selectedFile = memState.files[0].name;
    } else if (memState.selectedFile && !memState.files.some((f) => f.name === memState.selectedFile)) {
      memState.selectedFile = memState.files[0]?.name || null;
    }
    renderShell();
  } catch (err) {
    showToast(`读取记忆文件失败：${err.message}`, 'error');
  }
}

async function loadSingleFile(name) {
  memState.selectedFileRaw = null;
  renderBody();
  try {
    const res = await api.getMemoryFile(name);
    memState.selectedFileRaw = res.raw ?? res.content ?? '';
    renderBody();
  } catch (err) {
    showToast(`读取原文失败：${err.message}`, 'error');
  }
}

async function loadConflicts() {
  try {
    const res = await api.getMemoryConflicts();
    memState.conflicts = res.conflicts || [];
    renderShell();
  } catch (err) {
    showToast(`读取冲突失败：${err.message}`, 'error');
  }
}

async function loadTrash() {
  try {
    const res = await api.getMemoryTrash();
    memState.trash = res.records || [];
    renderBody();
  } catch (err) {
    showToast(`读取回收站失败：${err.message}`, 'error');
  }
}

async function loadAll() {
  try {
    const [stRes, fRes, cRes] = await Promise.all([
      api.getMemoryStatus().catch(() => null),
      api.getMemoryFiles(memState.search, true).catch(() => ({ files: [] })),
      api.getMemoryConflicts().catch(() => ({ conflicts: [] })),
    ]);
    memState.status = stRes;
    memState.files = fRes.files || [];
    memState.conflicts = cRes.conflicts || [];
    if (!memState.selectedFile && memState.files.length) {
      memState.selectedFile = memState.files[0].name;
    }
  } catch {}
  renderShell();
}

export function initMemory(el) {
  container = el;
  renderShell();
}

export async function onActivateMemory() {
  if (state.pendingMemoryView) {
    memState.view = state.pendingMemoryView;
    state.pendingMemoryView = null;
  }
  if (state.pendingMemoryFile) {
    memState.selectedFile = state.pendingMemoryFile;
    memState.view = 'files';
    state.pendingMemoryFile = null;
  }
  await loadAll();
}
