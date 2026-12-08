import { api } from '../api.js';
import { icon } from '../icons.js';
import { esc, formatRelativeTime, renderMarkdown, showToast, openModal } from '../utils.js';

let container = null;

const pState = {
  config: null,
  draftPatrol: null,
  draftBeszel: null,
  timers: [],
  timerFilter: 'open', // 'open' | 'all'
  history: [],
  saving: false,
  runningMode: null,
  beszelInline: false,
};

function cloneConfigToDraft(cfg) {
  const p = cfg?.patrol || {};
  pState.draftPatrol = {
    enabled: !!p.enabled,
    interval_minutes: Number(p.interval_minutes || 20),
    briefing_times: Array.isArray(p.briefing_times) ? [...p.briefing_times] : ['11:50', '23:00'],
    quiet_hours: {
      start: p.quiet_hours?.start || '00:00',
      end: p.quiet_hours?.end || '09:00',
    },
    alert_levels: p.alert_levels || { auto_heal: 'silent', high: 'wechat', decision: 'wechat' },
  };
  pState.draftBeszel = {
    url: cfg?.beszel?.url || '',
    embed_allowed: !!cfg?.beszel?.embed_allowed,
  };
}

function timerKindLabel(k) {
  if (k === 'self') return { text: 'self · 自唤醒', cls: 'purple' };
  if (k === 'selftask' || k === 'self_task') return { text: 'selftask · 慢活', cls: 'cyan' };
  return { text: 'remind · 提醒', cls: 'accent' };
}

function historyKindLabel(k) {
  const map = {
    patrol: ['守护巡检', 'green'],
    briefing: ['定时简报', 'accent'],
    timer: ['闹钟触发', 'purple'],
    selfrun: ['自主慢活', 'cyan'],
    digest: ['每日摘要', ''],
  };
  return map[k] || [k || '事件', ''];
}

function render() {
  if (!container) return;
  if (!pState.draftPatrol) {
    container.innerHTML = `
      <div class="page-header"><div class="page-header-left"><h1 class="page-title">唤醒与巡检中心</h1></div></div>
      <div class="page-scroll"><div class="empty-state"><span class="spinner"></span><div>正在读取巡检与闹钟配置…</div></div></div>`;
    return;
  }

  const dp = pState.draftPatrol;
  const db = pState.draftBeszel;
  const al = dp.alert_levels || {};

  container.innerHTML = `
    <div class="page-header">
      <div class="page-header-left">
        <h1 class="page-title">
          唤醒与巡检中心
          <span class="pill ${dp.enabled ? 'green' : ''}">${dp.enabled ? 'Patrol 已开启' : 'Patrol 已静音关闭'}</span>
        </h1>
        <div class="page-subtitle mono" style="font-size:11.5px">
          ${esc(pState.config?.config_path || 'xiaor.yaml')} · 四层混合唤醒（0-token 守护 / 实时事件 / 自主闹钟 / 定时简报）
        </div>
      </div>
      <div class="page-actions">
        <button type="button" class="btn btn-sm" id="pt-run-check" ${pState.runningMode ? 'disabled' : ''}>
          ${pState.runningMode === 'check' ? '<span class="spinner"></span>' : icon('play', 13)} 试跑巡检 (Dry-Run)
        </button>
        <button type="button" class="btn btn-sm" id="pt-run-briefing" ${pState.runningMode ? 'disabled' : ''}>
          ${pState.runningMode === 'briefing' ? '<span class="spinner"></span>' : icon('sparkles', 13)} 试跑简报 (Dry-Run)
        </button>
        <button type="button" class="icon-btn bordered" id="pt-refresh" title="刷新全部状态">${icon('refresh', 14)}</button>
      </div>
    </div>

    <div class="page-scroll">
      <div class="page-container">
        <!-- Hero Switch: patrol.enabled -->
        <div class="hero-toggle-card ${dp.enabled ? 'enabled' : ''}">
          <div style="display:flex;align-items:center;gap:14px;min-width:0">
            <div class="empty-state-icon" style="background:${dp.enabled ? 'var(--green-soft)' : 'var(--bg-subtle)'};color:${dp.enabled ? 'var(--green-text)' : 'var(--text-tertiary)'}">
              ${icon('bellRing', 22)}
            </div>
            <div>
              <div style="font-size:15px;font-weight:650">
                巡检与每日简报模块（patrol-briefing）
              </div>
              <div style="font-size:12.5px;color:var(--text-secondary);margin-top:2px">
                ${dp.enabled
                  ? '当前已开启：按设定周期执行 0-token 硬检查、可自愈项静默处理，高危告警与定时简报自动触达。'
                  : '当前已关闭：后台完全静音零巡检触发（适合单机 WSL2 或无需定时简报的用户）。'}
              </div>
            </div>
          </div>
          <label class="switch" style="transform:scale(1.15)" title="切换 patrol.enabled 并立即写入 xiaor.yaml">
            <input type="checkbox" id="pt-hero-toggle" ${dp.enabled ? 'checked' : ''} ${pState.saving ? 'disabled' : ''} />
            <span class="switch-track"></span>
          </label>
        </div>

        <!-- Middle 2 columns: Patrol Schedule Config + Xiaor Alarms -->
        <div class="grid-2">
          <!-- Patrol Schedule & Quiet Hours -->
          <div class="card" style="display:flex;flex-direction:column;gap:14px">
            <div class="card-header" style="margin-bottom:0">
              <div class="card-title">${icon('clock', 16)} 简报时间点与免打扰配置</div>
              <button type="button" class="btn btn-sm btn-primary" id="pt-save-cfg" ${pState.saving ? 'disabled' : ''}>
                ${pState.saving ? '<span class="spinner"></span>' : icon('save', 13)} 保存配置
              </button>
            </div>

            <div class="form-field">
              <label class="form-label">每日定时简报时间点（HH:MM）</label>
              <div class="time-chip-list">
                ${dp.briefing_times.map((tm, idx) => `
                  <span class="time-chip">
                    ${esc(tm)}
                    <button type="button" class="icon-btn subtle" data-rm-time="${idx}" style="width:16px;height:16px" title="移除此时间点">${icon('x', 11)}</button>
                  </span>
                `).join('')}
                <div style="display:inline-flex;align-items:center;gap:5px">
                  <input type="time" class="input input-sm mono" id="pt-new-time" value="18:00" style="width:108px" />
                  <button type="button" class="btn btn-xs" id="pt-add-time">${icon('plus', 12)} 添加</button>
                </div>
              </div>
            </div>

            <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
              <div class="form-field">
                <label class="form-label">免打扰开始</label>
                <input type="time" class="input input-sm mono" id="pt-quiet-start" value="${esc(dp.quiet_hours.start)}" />
              </div>
              <div class="form-field">
                <label class="form-label">免打扰结束</label>
                <input type="time" class="input input-sm mono" id="pt-quiet-end" value="${esc(dp.quiet_hours.end)}" />
              </div>
              <div class="form-field">
                <label class="form-label">0-token 巡检间隔（分）</label>
                <input type="number" class="input input-sm mono" id="pt-interval" min="5" max="180" value="${esc(dp.interval_minutes)}" />
              </div>
            </div>

            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding-top:6px;border-top:1px solid var(--border-subtle);font-size:12px;color:var(--text-secondary)">
              <span>分级响应策略：</span>
              <span class="pill">自愈项 → ${esc(al.auto_heal || 'silent')}</span>
              <span class="pill amber">高危告警 → ${esc(al.high || 'wechat')}</span>
              <span class="pill accent">待拍板 → ${esc(al.decision || 'wechat')}</span>
            </div>
          </div>

          <!-- Xiaor Self / SelfTask / Remind Alarms -->
          <div class="card" style="display:flex;flex-direction:column;gap:12px">
            <div class="card-header" style="margin-bottom:0">
              <div class="card-title">${icon('bolt', 16)} 小r 自主闹钟（self / selftask / remind）</div>
              <div style="display:flex;align-items:center;gap:6px">
                <div class="segmented">
                  <button type="button" class="seg-btn ${pState.timerFilter === 'open' ? 'active' : ''}" data-tm-filter="open">待触发</button>
                  <button type="button" class="seg-btn ${pState.timerFilter === 'all' ? 'active' : ''}" data-tm-filter="all">全部</button>
                </div>
                <button type="button" class="btn btn-xs btn-primary" id="pt-add-timer">${icon('plus', 12)} 新增</button>
              </div>
            </div>

            ${!pState.timers.length
              ? '<div class="empty-state" style="padding:26px 12px"><div class="empty-state-title">暂无闹钟记录</div><div class="empty-state-desc">可点击「新增」为小r 添加 remind 提醒或 self / selftask 自主唤醒闹钟。</div></div>'
              : `<div class="feed-list" style="max-height:280px;overflow-y:auto">
                  ${pState.timers.map((t) => {
                    const kl = timerKindLabel(t.kind);
                    const isOpen = t.status === 'open';
                    return `
                      <div class="feed-item">
                        <div class="feed-item-main">
                          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:3px">
                            <span class="pill ${kl.cls}">${esc(kl.text)}</span>
                            <span class="mono" style="font-size:12px;font-weight:600">${esc(t.due_at || '')}</span>
                            ${t.due_ts ? `<span style="font-size:11px;color:var(--text-tertiary)">(${formatRelativeTime(t.due_ts)})</span>` : ''}
                            ${!isOpen ? `<span class="pill">${esc(t.status)}</span>` : ''}
                          </div>
                          <div style="font-size:12.5px;color:var(--text-primary)">${esc(t.note || '')}</div>
                        </div>
                        ${isOpen ? `<button type="button" class="icon-btn subtle" data-del-timer="${esc(t.id)}" title="取消此闹钟" style="color:var(--red)">${icon('trash', 13)}</button>` : ''}
                      </div>`;
                  }).join('')}
                </div>`}
          </div>
        </div>

        <!-- Patrol & Briefing Timeline -->
        <div class="card">
          <div class="card-header">
            <div class="card-title">${icon('history', 16)} 最近巡检与简报历史时间线</div>
            <span style="font-size:11.5px;color:var(--text-tertiary)">展示最近 ${pState.history.length} 条记录</span>
          </div>
          ${!pState.history.length
            ? '<div class="empty-state" style="padding:26px"><div class="empty-state-desc">暂无历史巡检或简报记录，可点击右上角「试跑巡检 (Dry-Run)」即时检验。</div></div>'
            : `<div class="timeline">
                ${pState.history.map((h) => {
                  const [label, pillCls] = historyKindLabel(h.kind);
                  const dotCls = h.level === 'error' ? 'err' : h.level === 'warn' ? 'warn' : 'ok';
                  return `
                    <div class="timeline-item">
                      <span class="timeline-dot ${dotCls}"></span>
                      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:4px">
                        <div style="display:flex;align-items:center;gap:7px">
                          <span class="pill ${pillCls}">${esc(label)}</span>
                          <span style="font-weight:600;font-size:13px">${esc(h.title || '巡检事件')}</span>
                        </div>
                        <div style="display:flex;align-items:center;gap:8px;font-size:11.5px;color:var(--text-tertiary)">
                          ${h.source ? `<span class="mono">${esc(h.source)}</span>` : ''}
                          <span>${formatRelativeTime(h.ts)}</span>
                        </div>
                      </div>
                      ${h.summary
                        ? (h.kind === 'digest' || h.summary.includes('\n## ') || h.summary.includes('\n### '))
                          ? `<details class="thinking-capsule" style="margin-top:4px"><summary><span class="chev">${icon('chevronRight', 12)}</span> 展开完整摘要</summary><div class="md-body" style="padding:10px 12px;font-size:12.5px">${renderMarkdown(h.summary)}</div></details>`
                          : `<div style="font-size:12.5px;color:var(--text-secondary);white-space:pre-wrap">${esc(h.summary)}</div>`
                        : ''}
                    </div>`;
                }).join('')}
              </div>`}
        </div>

        <!-- Beszel Optional Monitoring Entry / Embed Toggle -->
        <div class="card">
          <div class="card-header" style="margin-bottom:${pState.beszelInline ? '12px' : '0'};flex-wrap:wrap">
            <div class="card-title">
              ${icon('activity', 16)} Beszel 主机监控（只读入口）
              ${db.url ? `<span class="mono pill">${esc(db.url)}</span>` : '<span class="pill">未配置 URL</span>'}
            </div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <button type="button" class="btn btn-xs" id="pt-edit-beszel">${icon('edit', 12)} 配置地址</button>
              ${db.url ? `
                <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary);cursor:pointer">
                  <input type="checkbox" id="pt-toggle-beszel-embed" ${pState.beszelInline ? 'checked' : ''} />
                  页内展开预览
                </label>
                <a class="btn btn-xs btn-primary" href="${esc(db.url)}" target="_blank" rel="noopener noreferrer">
                  ${icon('externalLink', 12)} 新窗口打开
                </a>` : ''}
            </div>
          </div>
          ${pState.beszelInline && db.url ? `
            <div style="border:1px solid var(--border-subtle);border-radius:var(--radius-md);overflow:hidden;height:520px;background:var(--bg-app)">
              <iframe src="${esc(db.url)}" title="Beszel 监控面板" style="width:100%;height:100%;border:none"></iframe>
            </div>` : ''}
        </div>
      </div>
    </div>`;

  bindEvents();
}

function bindEvents() {
  container.querySelector('#pt-refresh')?.addEventListener('click', loadAll);
  container.querySelector('#pt-run-check')?.addEventListener('click', () => runDry('check'));
  container.querySelector('#pt-run-briefing')?.addEventListener('click', () => runDry('briefing'));

  // Hero toggle saves immediately
  container.querySelector('#pt-hero-toggle')?.addEventListener('change', async (e) => {
    pState.draftPatrol.enabled = e.target.checked;
    await saveConfig();
  });

  // Briefing time chips
  container.querySelectorAll('[data-rm-time]').forEach((btn) => {
    btn.addEventListener('click', () => {
      pState.draftPatrol.briefing_times.splice(Number(btn.getAttribute('data-rm-time')), 1);
      render();
    });
  });

  container.querySelector('#pt-add-time')?.addEventListener('click', () => {
    const val = container.querySelector('#pt-new-time')?.value;
    if (!val) return;
    if (!pState.draftPatrol.briefing_times.includes(val)) {
      pState.draftPatrol.briefing_times.push(val);
      pState.draftPatrol.briefing_times.sort();
      render();
    }
  });

  container.querySelector('#pt-quiet-start')?.addEventListener('change', (e) => {
    pState.draftPatrol.quiet_hours.start = e.target.value;
  });
  container.querySelector('#pt-quiet-end')?.addEventListener('change', (e) => {
    pState.draftPatrol.quiet_hours.end = e.target.value;
  });
  container.querySelector('#pt-interval')?.addEventListener('change', (e) => {
    pState.draftPatrol.interval_minutes = Math.max(5, Number(e.target.value) || 20);
  });

  container.querySelector('#pt-save-cfg')?.addEventListener('click', saveConfig);

  // Timers
  container.querySelectorAll('[data-tm-filter]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      pState.timerFilter = btn.getAttribute('data-tm-filter');
      await loadTimers();
      render();
    });
  });

  container.querySelector('#pt-add-timer')?.addEventListener('click', openAddTimerModal);

  container.querySelectorAll('[data-del-timer]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.getAttribute('data-del-timer');
      openModal({
        title: '取消此闹钟？',
        confirmText: '确认取消',
        danger: true,
        bodyHtml: '<div style="font-size:13px">闹钟将被标记为 cancelled，不会再触发唤醒。</div>',
        onConfirm: async () => {
          await api.deletePatrolTimer(id);
          showToast('闹钟已取消', 'success');
          await loadTimers();
          render();
        },
      });
    });
  });

  // Beszel
  container.querySelector('#pt-toggle-beszel-embed')?.addEventListener('change', (e) => {
    pState.beszelInline = e.target.checked;
    render();
  });

  container.querySelector('#pt-edit-beszel')?.addEventListener('click', () => {
    openModal({
      title: '配置 Beszel 监控地址',
      confirmText: '保存',
      bodyHtml: `
        <div class="form-field">
          <label class="form-label">Beszel 只读 URL（留空则隐藏入口）</label>
          <input type="url" class="input mono" id="pt-beszel-url" placeholder="http://100.x.x.x:8090" value="${esc(pState.draftBeszel.url)}" />
        </div>`,
      onConfirm: async (root) => {
        pState.draftBeszel.url = root.querySelector('#pt-beszel-url').value.trim();
        await saveConfig();
      },
    });
  });
}

function openAddTimerModal() {
  openModal({
    title: '新增小r 闹钟',
    confirmText: '创建闹钟',
    bodyHtml: `
      <div class="form-field">
        <label class="form-label">闹钟类型</label>
        <select class="select" id="tm-kind">
          <option value="remind">remind — 定时提醒主人</option>
          <option value="self">self — 小r 自主检查唤醒（间隔 ≥10m）</option>
          <option value="selftask">selftask — 后台慢活自执行</option>
        </select>
      </div>
      <div class="form-field">
        <label class="form-label">触发时间（支持 +30m / +2h / +1d / HH:MM / YYYY-MM-DD HH:MM）</label>
        <input type="text" class="input mono" id="tm-when" value="+1h" />
        <div style="display:flex;gap:6px;margin-top:4px;flex-wrap:wrap">
          ${['+30m', '+1h', '+2h', '23:00'].map((q) => `<button type="button" class="btn btn-xs" data-quick-when="${q}">${q}</button>`).join('')}
        </div>
      </div>
      <div class="form-field">
        <label class="form-label">提醒内容或自唤醒指令</label>
        <textarea class="textarea" id="tm-note" rows="3" placeholder="例如：检查实验脚本收口情况并汇总"></textarea>
      </div>`,
    onMount: (root) => {
      root.querySelectorAll('[data-quick-when]').forEach((b) => {
        b.addEventListener('click', () => {
          root.querySelector('#tm-when').value = b.getAttribute('data-quick-when');
        });
      });
      root.querySelector('#tm-note')?.focus();
    },
    onConfirm: async (root) => {
      const kind = root.querySelector('#tm-kind').value;
      const when = root.querySelector('#tm-when').value.trim();
      const note = root.querySelector('#tm-note').value.trim();
      if (!when || !note) {
        showToast('请填写触发时间与内容', 'warn');
        return false;
      }
      await api.createPatrolTimer({ kind, when, note });
      showToast('闹钟已创建', 'success');
      await loadTimers();
      render();
    },
  });
}

async function saveConfig() {
  pState.saving = true;
  render();
  try {
    const res = await api.savePatrolConfig({
      patrol: {
        enabled: pState.draftPatrol.enabled,
        interval_minutes: pState.draftPatrol.interval_minutes,
        briefing_times: pState.draftPatrol.briefing_times,
        quiet_hours: pState.draftPatrol.quiet_hours,
      },
      beszel: {
        url: pState.draftBeszel.url,
        embed_allowed: pState.draftBeszel.embed_allowed,
      },
    });
    pState.config = res;
    cloneConfigToDraft(res);
    showToast('配置已写入 xiaor.yaml', 'success');
  } catch (err) {
    showToast(`保存配置失败：${err.message}`, 'error');
  } finally {
    pState.saving = false;
    render();
  }
}

async function runDry(mode) {
  pState.runningMode = mode;
  render();
  try {
    const res = await api.runPatrol(mode, true);
    openModal({
      title: `${mode === 'briefing' ? '简报' : '0-token 守护巡检'} Dry-Run 结果`,
      hideFooter: true,
      bodyHtml: `
        <div style="display:flex;gap:8px;align-items:center">
          <span class="pill ${res.exit_code === 0 ? 'green' : 'red'}">exit_code: ${res.exit_code}</span>
          <span class="pill">dry_run: true（未发微信）</span>
          ${res.ran_at ? `<span style="font-size:11.5px;color:var(--text-tertiary)">${esc(res.ran_at)}</span>` : ''}
        </div>
        <pre style="margin:0;padding:12px;border-radius:var(--radius-sm);background:var(--bg-code);border:1px solid var(--border-subtle);font-size:12px;white-space:pre-wrap;max-height:420px;overflow:auto">${esc(res.output || '（无输出）')}</pre>`,
    });
    await loadHistory();
  } catch (err) {
    showToast(`试跑失败：${err.message}`, 'error');
  } finally {
    pState.runningMode = null;
    render();
  }
}

async function loadTimers() {
  try {
    const res = await api.getPatrolTimers(pState.timerFilter);
    pState.timers = res.timers || [];
  } catch {}
}

async function loadHistory() {
  try {
    const res = await api.getPatrolHistory(30);
    pState.history = res.items || [];
  } catch {}
}

async function loadAll() {
  try {
    const [cfg, tm, hist] = await Promise.all([
      api.getPatrolConfig(),
      api.getPatrolTimers(pState.timerFilter).catch(() => ({ timers: [] })),
      api.getPatrolHistory(30).catch(() => ({ items: [] })),
    ]);
    pState.config = cfg;
    cloneConfigToDraft(cfg);
    pState.timers = tm.timers || [];
    pState.history = hist.items || [];
  } catch (err) {
    showToast(`加载巡检中心失败：${err.message}`, 'error');
    if (!pState.draftPatrol) cloneConfigToDraft({});
  }
  render();
}

export function initPatrol(el) {
  container = el;
  render();
}

export async function onActivatePatrol() {
  await loadAll();
}
