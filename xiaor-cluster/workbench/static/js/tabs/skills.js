import { api } from '../api.js';
import { icon } from '../icons.js';
import { esc, renderMarkdown, showToast, openModal } from '../utils.js';

let container = null;

const skState = {
  subTab: 'skills', // 'skills' | 'mcp'
  status: null,
  matrix: null,
  mcpTargets: [],
  category: 'all',
  search: '',
  instantApply: true,
  syncing: false,
  togglingCells: new Set(),
  // Right drawer for SKILL.md
  drawerSkill: null, // {id, category, name}
  drawerDoc: null,   // {content, frontmatter}
  drawerMode: 'preview', // 'preview' | 'edit'
  drawerDraft: '',
  drawerSaving: false,
};

const CAT_LABELS = {
  all: '全部',
  core: 'core · 小r轻量',
  equip: 'equip · 重装备卡',
  academic: 'academic · 学术',
  tools: 'tools · 通用工具',
  _archive: '_archive · 归档',
};

function catPillClass(cat) {
  if (cat === 'core') return 'accent';
  if (cat === 'equip') return 'purple';
  if (cat === 'academic') return 'cyan';
  if (cat === 'tools') return 'green';
  return '';
}

function renderShell() {
  const broken = skState.status?.broken_links || 0;
  const head = skState.status?.head;

  container.innerHTML = `
    <div class="page-header">
      <div class="page-header-left">
        <h1 class="page-title">
          Skills &amp; MCP 中心
          ${skState.status?.available
            ? `<span class="pill ${broken > 0 ? 'red' : 'green'}">${broken > 0 ? `${broken} 个断链` : '0 断链'}</span>`
            : ''}
        </h1>
        <div class="page-subtitle mono" style="font-size:11.5px">
          ${head ? `skills-hub @${esc(head)}` : '中央技能软链分发矩阵与各目标 MCP 开关面板'}
          ${skState.matrix?.manifest_path ? ` · ${esc(skState.matrix.manifest_path)}` : ''}
        </div>
      </div>

      <div class="page-actions">
        <div class="segmented">
          <button type="button" class="seg-btn ${skState.subTab === 'skills' ? 'active' : ''}" data-sk-sub="skills">
            ${icon('puzzle', 13)} Skills 矩阵
          </button>
          <button type="button" class="seg-btn ${skState.subTab === 'mcp' ? 'active' : ''}" data-sk-sub="mcp">
            ${icon('server', 13)} MCP 开关
          </button>
        </div>
        <button type="button" class="btn btn-sm btn-primary" id="sk-btn-sync" ${skState.syncing ? 'disabled' : ''}>
          ${skState.syncing ? '<span class="spinner"></span>' : icon('refresh', 14)} 一键应用同步
        </button>
      </div>
    </div>

    <div class="split-layout" id="sk-body"></div>`;

  container.querySelectorAll('[data-sk-sub]').forEach((btn) => {
    btn.addEventListener('click', () => {
      skState.subTab = btn.getAttribute('data-sk-sub');
      renderShell();
      if (skState.subTab === 'mcp' && !skState.mcpTargets.length) loadMcp();
    });
  });

  container.querySelector('#sk-btn-sync')?.addEventListener('click', handleSyncSkills);
  renderBody();
}

function renderBody() {
  const body = container?.querySelector('#sk-body');
  if (!body) return;
  if (skState.subTab === 'mcp') {
    renderMcpView(body);
  } else {
    renderSkillsMatrixView(body);
  }
}

function renderSkillsMatrixView(body) {
  const mx = skState.matrix;
  if (!mx) {
    body.innerHTML = '<div class="split-main"><div class="empty-state" style="height:100%"><span class="spinner"></span><div>正在加载 Skills 分发矩阵…</div></div></div>';
    return;
  }

  if (mx.available === false) {
    body.innerHTML = `
      <div class="split-main">
        <div class="empty-state" style="height:100%">
          <div class="empty-state-icon">${icon('puzzle', 22)}</div>
          <div class="empty-state-title">尚未检测到 skills-hub</div>
          <div class="empty-state-desc">请先初始化中央技能库（skills-sync init）后刷新本页。</div>
        </div>
      </div>`;
    return;
  }

  const categories = ['all', ...(mx.categories || ['core', 'equip', 'academic', 'tools', '_archive'])];
  const skills = (mx.skills || []).filter((s) => {
    if (skState.category !== 'all' && s.category !== skState.category) return false;
    if (skState.search) {
      const q = skState.search.toLowerCase();
      return (s.name || '').toLowerCase().includes(q)
        || (s.description || '').toLowerCase().includes(q)
        || (s.id || '').toLowerCase().includes(q);
    }
    return true;
  });
  const targets = mx.targets || [];

  body.innerHTML = `
    <div class="split-main">
      <!-- Filter bar -->
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 16px;border-bottom:1px solid var(--border-subtle);flex-wrap:wrap">
        <div class="filter-pills">
          ${categories.map((c) => `
            <button type="button" class="filter-pill ${skState.category === c ? 'active' : ''}" data-sk-cat="${esc(c)}">
              ${esc(CAT_LABELS[c] || c)}
            </button>
          `).join('')}
        </div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary);cursor:pointer" title="勾选复选框时立即触发软链 apply">
            <input type="checkbox" id="sk-chk-instant" ${skState.instantApply ? 'checked' : ''} />
            勾选即生效
          </label>
          <div class="search-wrap" style="width:200px">
            <span class="search-icon">${icon('search', 13)}</span>
            <input type="text" class="input input-sm" id="sk-search" placeholder="筛选技能名/描述…" value="${esc(skState.search)}" />
          </div>
        </div>
      </div>

      <!-- Matrix Table -->
      <div class="matrix-wrap">
        ${!skills.length
          ? '<div class="empty-state"><div class="empty-state-title">没有匹配的 Skill</div></div>'
          : `<table class="matrix-table">
              <thead>
                <tr>
                  <th>Skill（点击行预览 / 编辑 SKILL.md）</th>
                  ${targets.map((t) => `
                    <th title="${esc((t.label ? `${t.label}\n` : '') + (t.dir || t.id))}">
                      <div style="font-size:12px;color:var(--text-primary)">${esc(t.node || '')}</div>
                      <div style="font-size:11px;font-weight:500;color:var(--text-tertiary)">${esc(t.target || t.cli || t.id)}</div>
                      <div style="margin-top:3px;display:flex;gap:3px;justify-content:center;flex-wrap:wrap">
                        ${t.is_local ? '<span class="pill green" style="font-size:9.5px;padding:0 5px">本机</span>' : '<span class="pill" style="font-size:9.5px;padding:0 5px">远端</span>'}
                        ${t.broken_links?.length ? `<span class="pill red" style="font-size:9.5px;padding:0 5px">${t.broken_links.length} 断链</span>` : ''}
                      </div>
                    </th>
                  `).join('')}
                </tr>
              </thead>
              <tbody>
                ${skills.map((s) => {
                  const selected = skState.drawerSkill?.id === s.id;
                  return `
                    <tr class="${selected ? 'selected' : ''}">
                      <td data-open-skill="${esc(s.category)}/${esc(s.name)}">
                        <div style="display:flex;align-items:center;gap:6px">
                          <span style="font-weight:600;color:var(--text-primary)">${esc(s.name)}</span>
                          <span class="pill ${catPillClass(s.category)}" style="font-size:10px">${esc(s.category)}</span>
                        </div>
                        <div style="font-size:11.5px;color:var(--text-tertiary);margin-top:2px;max-width:340px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(s.description || '')}">
                          ${esc(s.description || '点击查看 SKILL.md')}
                        </div>
                      </td>
                      ${targets.map((t) => {
                        const enabledSet = new Set(t.enabled_skills || []);
                        const checked = enabledSet.has(s.id) || enabledSet.has(s.name);
                        const cellKey = `${t.id}::${s.id}`;
                        const busy = skState.togglingCells.has(cellKey);
                        return `
                          <td>
                            ${busy
                              ? '<span class="spinner" style="width:14px;height:14px"></span>'
                              : `<input type="checkbox" class="matrix-check" data-mx-target="${esc(t.id)}" data-mx-skill="${esc(s.id)}" ${checked ? 'checked' : ''} aria-label="${esc(t.label || t.id)} - ${esc(s.name)}" />`}
                          </td>`;
                      }).join('')}
                    </tr>`;
                }).join('')}
              </tbody>
            </table>`}
      </div>
    </div>

    ${skState.drawerSkill ? renderSkillDrawer() : ''}`;

  // Bind matrix events
  body.querySelectorAll('[data-sk-cat]').forEach((btn) => {
    btn.addEventListener('click', () => {
      skState.category = btn.getAttribute('data-sk-cat');
      renderBody();
    });
  });

  body.querySelector('#sk-chk-instant')?.addEventListener('change', (e) => {
    skState.instantApply = e.target.checked;
  });

  body.querySelector('#sk-search')?.addEventListener('input', (e) => {
    skState.search = e.target.value;
    renderBody();
    const inp = body.querySelector('#sk-search');
    if (inp) {
      inp.focus();
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
  });

  body.querySelectorAll('[data-open-skill]').forEach((td) => {
    td.addEventListener('click', () => {
      const [category, name] = td.getAttribute('data-open-skill').split('/');
      openSkillDoc(category, name);
    });
  });

  body.querySelectorAll('[data-mx-target]').forEach((chk) => {
    chk.addEventListener('change', async () => {
      const targetId = chk.getAttribute('data-mx-target');
      const skillId = chk.getAttribute('data-mx-skill');
      const enabled = chk.checked;
      await handleToggleCell(targetId, skillId, enabled);
    });
  });

  bindDrawerEvents(body);
}

function renderSkillDrawer() {
  const sk = skState.drawerSkill;
  const doc = skState.drawerDoc;
  const fm = doc?.frontmatter || {};

  return `
    <aside class="split-drawer">
      <div class="pane-header" style="height:auto;padding:11px 14px">
        <div style="min-width:0">
          <div style="font-weight:650;font-size:13.5px;display:flex;align-items:center;gap:6px">
            <span class="pill ${catPillClass(sk.category)}">${esc(sk.category)}</span>
            <span class="mono">${esc(sk.name)}</span>
          </div>
          <div class="mono" style="font-size:11px;color:var(--text-tertiary)">${esc(sk.category)}/${esc(sk.name)}/SKILL.md</div>
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          <div class="segmented">
            <button type="button" class="seg-btn ${skState.drawerMode === 'preview' ? 'active' : ''}" data-dr-mode="preview">预览</button>
            <button type="button" class="seg-btn ${skState.drawerMode === 'edit' ? 'active' : ''}" data-dr-mode="edit">编辑</button>
          </div>
          <button type="button" class="icon-btn subtle" id="sk-dr-close" title="关闭抽屉">${icon('x', 15)}</button>
        </div>
      </div>

      ${!doc
        ? '<div class="empty-state" style="flex:1"><span class="spinner"></span><div>读取 SKILL.md…</div></div>'
        : skState.drawerMode === 'preview'
          ? `<div class="pane-scroll" style="padding:14px 16px">
              ${Object.keys(fm).length ? `
                <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--border-subtle)">
                  ${Object.entries(fm).map(([k, v]) => `<span class="pill">${esc(k)}: ${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</span>`).join('')}
                </div>` : ''}
              <div class="md-body">${renderMarkdown((doc.content || '').replace(/^---[\s\S]*?---\s*/, ''))}</div>
            </div>`
          : `<div style="flex:1;display:flex;flex-direction:column;padding:12px 14px;gap:10px;min-height:0">
              <textarea class="textarea mono" id="sk-dr-ta" style="flex:1;font-size:12px;resize:none">${esc(skState.drawerDraft)}</textarea>
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
                <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary)">
                  <input type="checkbox" id="sk-dr-sync" checked /> 保存后立即同步
                </label>
                <button type="button" class="btn btn-sm btn-primary" id="sk-dr-save" ${skState.drawerSaving ? 'disabled' : ''}>
                  ${skState.drawerSaving ? '<span class="spinner"></span>' : icon('save', 13)} 保存 SKILL.md
                </button>
              </div>
            </div>`}
    </aside>`;
}

function bindDrawerEvents(body) {
  body.querySelector('#sk-dr-close')?.addEventListener('click', () => {
    skState.drawerSkill = null;
    skState.drawerDoc = null;
    renderBody();
  });

  body.querySelectorAll('[data-dr-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      skState.drawerMode = btn.getAttribute('data-dr-mode');
      renderBody();
    });
  });

  const ta = body.querySelector('#sk-dr-ta');
  ta?.addEventListener('input', () => { skState.drawerDraft = ta.value; });
  ta?.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();
      saveSkillDoc();
    }
  });

  body.querySelector('#sk-dr-save')?.addEventListener('click', saveSkillDoc);
}

async function openSkillDoc(category, name) {
  skState.drawerSkill = { id: `${category}/${name}`, category, name };
  skState.drawerDoc = null;
  skState.drawerMode = 'preview';
  renderBody();
  try {
    const doc = await api.getSkillDoc(category, name);
    skState.drawerDoc = doc;
    skState.drawerDraft = doc.content || '';
    renderBody();
  } catch (err) {
    showToast(`读取 SKILL.md 失败：${err.message}`, 'error');
  }
}

async function saveSkillDoc() {
  if (!skState.drawerSkill) return;
  const content = skState.drawerDraft;
  if (!content.trim().startsWith('---')) {
    showToast('SKILL.md 必须以 --- YAML frontmatter 开头', 'warn');
    return;
  }
  const syncAfter = !!container?.querySelector('#sk-dr-sync')?.checked;
  skState.drawerSaving = true;
  renderBody();
  try {
    await api.saveSkillDoc(skState.drawerSkill.category, skState.drawerSkill.name, content, syncAfter);
    if (skState.drawerDoc) skState.drawerDoc.content = content;
    showToast(`SKILL.md 已保存${syncAfter ? '并同步' : ''}`, 'success');
  } catch (err) {
    showToast(`保存失败：${err.message}`, 'error');
  } finally {
    skState.drawerSaving = false;
    renderBody();
  }
}

async function handleToggleCell(targetId, skillId, enabled) {
  const key = `${targetId}::${skillId}`;
  skState.togglingCells.add(key);
  renderBody();
  try {
    const res = await api.toggleSkillMatrix(targetId, skillId, enabled, skState.instantApply);
    // Update local matrix cache using backend authoritative target if returned
    const targets = skState.matrix?.targets || [];
    const idx = targets.findIndex((x) => x.id === targetId);
    if (idx !== -1) {
      if (res?.target) {
        targets[idx] = res.target;
      } else {
        const set = new Set(targets[idx].enabled_skills || []);
        if (enabled) set.add(skillId);
        else set.delete(skillId);
        targets[idx].enabled_skills = Array.from(set);
      }
    }
    showToast(`${targetId} ${enabled ? '已启用' : '已停用'} ${skillId}`, 'success');
  } catch (err) {
    showToast(`切换失败：${err.message}`, 'error');
  } finally {
    skState.togglingCells.delete(key);
    renderBody();
  }
}

async function handleSyncSkills() {
  skState.syncing = true;
  renderShell();
  try {
    await api.syncSkills('both');
    showToast('skills-sync 同步与软链应用完成', 'success');
    await loadSkills();
  } catch (err) {
    showToast(`同步失败：${err.message}`, 'error');
  } finally {
    skState.syncing = false;
    renderShell();
  }
}

/* ---------- MCP Panel ---------- */
function renderMcpView(body) {
  body.innerHTML = `
    <div class="split-main">
      <div class="page-scroll">
        <div class="page-container">
          ${!skState.mcpTargets.length
            ? '<div class="empty-state"><div class="empty-state-title">暂无目标 MCP 配置</div><div class="empty-state-desc">点击刷新或检查各目标的 MCP 设置</div></div>'
            : `<div class="grid-2">
                ${skState.mcpTargets.map((t) => `
                  <div class="card">
                    <div class="card-header">
                      <div class="card-title">
                        ${icon('server', 15)}
                        <span>${esc(t.target === 'router' ? '小r (router)' : t.target)}</span>
                        <span class="pill">${esc(t.kind || 'claude')}</span>
                      </div>
                      <div style="display:flex;gap:6px">
                        <button type="button" class="btn btn-xs" data-mcp-check="${esc(t.target)}">${icon('activity', 12)} 连通检测</button>
                        <button type="button" class="btn btn-xs btn-primary" data-mcp-add="${esc(t.target)}">${icon('plus', 12)} 添加</button>
                      </div>
                    </div>

                    ${!(t.servers || []).length
                      ? '<div style="font-size:12px;color:var(--text-tertiary);padding:8px 0">此目标尚未配置 MCP 服务器</div>'
                      : `<div class="feed-list">
                          ${t.servers.map((srv) => `
                            <div class="feed-item" style="align-items:center">
                              <div class="feed-item-main">
                                <div style="display:flex;align-items:center;gap:6px">
                                  <span style="font-weight:600;font-size:13px">${esc(srv.name)}</span>
                                  <span class="pill ${srv.enabled ? 'green' : ''}">${esc(srv.type || 'stdio')}</span>
                                </div>
                                <div class="mono" style="font-size:11.5px;color:var(--text-tertiary);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">
                                  ${esc(srv.url || [srv.command, ...(srv.args || [])].filter(Boolean).join(' ') || '—')}
                                </div>
                              </div>
                              <div style="display:flex;align-items:center;gap:8px">
                                <label class="switch switch-sm accent" title="${srv.enabled ? '点击禁用（配置安全暂存不丢失）' : '点击启用'}">
                                  <input type="checkbox" data-mcp-toggle="${esc(t.target)}::${esc(srv.name)}" ${srv.enabled ? 'checked' : ''} />
                                  <span class="switch-track"></span>
                                </label>
                                <button type="button" class="icon-btn subtle" data-mcp-del="${esc(t.target)}::${esc(srv.name)}" title="删除 MCP" style="color:var(--red)">
                                  ${icon('trash', 13)}
                                </button>
                              </div>
                            </div>
                          `).join('')}
                        </div>`}
                  </div>
                `).join('')}
              </div>`}
        </div>
      </div>
    </div>`;

  body.querySelectorAll('[data-mcp-toggle]').forEach((chk) => {
    chk.addEventListener('change', async () => {
      const [target, name] = chk.getAttribute('data-mcp-toggle').split('::');
      const enabled = chk.checked;
      chk.disabled = true;
      try {
        await api.toggleMcpServer(target, name, enabled);
        showToast(`${target} / ${name} 已${enabled ? '启用' : '禁用'}`, 'success');
        await loadMcp();
      } catch (err) {
        showToast(err.message, 'error');
        chk.checked = !enabled;
        chk.disabled = false;
      }
    });
  });

  body.querySelectorAll('[data-mcp-del]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const [target, name] = btn.getAttribute('data-mcp-del').split('::');
      openModal({
        title: `删除 MCP 服务器 ${name}`,
        confirmText: '确认删除',
        danger: true,
        bodyHtml: `<div style="font-size:13px">将从目标 <b>${esc(target)}</b> 永久移除 MCP 服务器 <b>${esc(name)}</b>。如只想临时停用，请改用开关。</div>`,
        onConfirm: async () => {
          await api.deleteMcpServer(target, name);
          showToast(`已删除 ${name}`, 'success');
          await loadMcp();
        },
      });
    });
  });

  body.querySelectorAll('[data-mcp-check]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = btn.getAttribute('data-mcp-check');
      btn.disabled = true;
      try {
        const res = await api.checkMcpTarget(target);
        openModal({
          title: `${target} MCP 连通检测结果`,
          hideFooter: true,
          bodyHtml: `<pre style="margin:0;padding:10px;background:var(--bg-code);border-radius:var(--radius-sm);font-size:12px;white-space:pre-wrap;max-height:360px;overflow:auto">${esc(res.out || res.err || '检测通过')}</pre>`,
        });
      } catch (err) {
        showToast(`检测失败：${err.message}`, 'error');
      } finally {
        btn.disabled = false;
      }
    });
  });

  body.querySelectorAll('[data-mcp-add]').forEach((btn) => {
    btn.addEventListener('click', () => openAddMcpModal(btn.getAttribute('data-mcp-add')));
  });
}

function openAddMcpModal(target) {
  openModal({
    title: `为 ${target} 添加 MCP 服务器`,
    confirmText: '保存',
    bodyHtml: `
      <div class="form-field">
        <label class="form-label">名称</label>
        <input type="text" class="input mono" id="mcp-add-name" placeholder="mcp-agent-mail" />
      </div>
      <div class="form-field">
        <label class="form-label">传输类型</label>
        <select class="select" id="mcp-add-type">
          <option value="http">http (Streamable HTTP)</option>
          <option value="sse">sse</option>
          <option value="stdio">stdio (本地命令)</option>
        </select>
      </div>
      <div class="form-field" id="mcp-field-url">
        <label class="form-label">URL</label>
        <input type="text" class="input mono" id="mcp-add-url" placeholder="http://127.0.0.1:8765/mcp/" />
      </div>
      <div class="form-field hidden" id="mcp-field-cmd">
        <label class="form-label">命令与参数（空格分隔）</label>
        <input type="text" class="input mono" id="mcp-add-cmd" placeholder="uvx mcp-server-example --flag" />
      </div>`,
    onMount: (root) => {
      const sel = root.querySelector('#mcp-add-type');
      const fUrl = root.querySelector('#mcp-field-url');
      const fCmd = root.querySelector('#mcp-field-cmd');
      sel?.addEventListener('change', () => {
        const isStdio = sel.value === 'stdio';
        fUrl.classList.toggle('hidden', isStdio);
        fCmd.classList.toggle('hidden', !isStdio);
      });
    },
    onConfirm: async (root) => {
      const name = root.querySelector('#mcp-add-name').value.trim();
      const type = root.querySelector('#mcp-add-type').value;
      if (!name) { showToast('请填写服务器名称', 'warn'); return false; }
      const payload = { name, type };
      if (type === 'stdio') {
        const parts = root.querySelector('#mcp-add-cmd').value.trim().split(/\s+/).filter(Boolean);
        if (!parts.length) { showToast('请填写启动命令', 'warn'); return false; }
        payload.command = parts[0];
        payload.args = parts.slice(1);
      } else {
        const url = root.querySelector('#mcp-add-url').value.trim();
        if (!url) { showToast('请填写 URL', 'warn'); return false; }
        payload.url = url;
      }
      await api.saveMcpServer(target, payload);
      showToast(`已添加 MCP ${name}`, 'success');
      await loadMcp();
    },
  });
}

async function loadSkills() {
  try {
    const [st, mx] = await Promise.all([
      api.getSkillsStatus().catch(() => null),
      api.getSkillsMatrix().catch(() => ({ available: false })),
    ]);
    skState.status = st;
    skState.matrix = mx;
  } catch (err) {
    showToast(`加载 Skills 失败：${err.message}`, 'error');
  }
  renderShell();
}

async function loadMcp() {
  try {
    const res = await api.getMcpTargets();
    skState.mcpTargets = res.targets || [];
  } catch (err) {
    showToast(`加载 MCP 配置失败：${err.message}`, 'error');
  }
  renderBody();
}

export function initSkills(el) {
  container = el;
}

export async function onActivateSkills() {
  if (!skState.matrix) renderShell();
  await Promise.all([loadSkills(), loadMcp()]);
}
