import { api } from '../api.js';
import { icon } from '../icons.js';
import { state, navigateTo, setBadge } from '../state.js';
import { esc, formatRelativeTime, renderMarkdown, showToast, openModal } from '../utils.js';

let container = null;
let loading = false;
let data = null;
let loadSequence = 0;

function quotaBarClass(pct) {
  if (pct >= 85) return 'danger';
  if (pct >= 60) return 'warn';
  return '';
}

function parsePercentFromText(text) {
  const m = String(text || '').match(/(\d+(?:\.\d+)?)\s*%/);
  return m ? Math.min(100, Math.max(0, Number(m[1]))) : null;
}

function renderQuotaCard(label, valueText, pct, subText = '', iconName = 'cpu') {
  const safePct = pct === null || Number.isNaN(pct) ? 0 : Math.min(100, Math.max(0, pct));
  return `
    <div class="card quota-card">
      <div class="quota-row">
        <span class="quota-label" style="display:flex;align-items:center;gap:6px">${icon(iconName, 14)} ${esc(label)}</span>
        <span class="quota-value">${esc(valueText)}</span>
      </div>
      <div class="progress-track">
        <div class="progress-fill ${quotaBarClass(safePct)}" style="width:${safePct.toFixed(1)}%"></div>
      </div>
      ${subText ? `<div style="font-size:11.5px;color:var(--text-tertiary)">${esc(subText)}</div>` : ''}
    </div>`;
}

function renderGuardStatus(name, tuning, details) {
  const labels = { default: '默认', loaded: '已加载', degraded: '降级，沿用快照', rejected: '拒收，回退默认值' };
  const warnings = Array.isArray(tuning?.warnings) ? tuning.warnings : [];
  const warn = warnings.length || ['degraded', 'rejected'].includes(tuning?.state);
  const statusLabel = tuning?.state ? ` 配置 ${labels[tuning.state] || tuning.state}` : '';
  return `
    <div style="grid-column:1/-1;display:flex;align-items:center;flex-wrap:wrap;gap:8px;overflow-wrap:anywhere">
      <span class="pill ${warn ? 'amber' : 'green'}">${esc(name + statusLabel)}</span>
      <span>${esc(details.join(' · '))}</span>
      ${warnings.map((message) => `<span style="color:var(--amber-text)">配置告警 · ${esc(message)}</span>`).join('')}
    </div>`;
}

function renderQuotasSection(d) {
  const cards = [];
  const gpuCards = d.live_state?.gpu?.cards || [];
  for (const g of gpuCards) {
    const vramPct = g.mem_total_mb ? (g.mem_mb / g.mem_total_mb) * 100 : (g.util || 0);
    const vramStr = g.mem_total_mb
      ? `${(g.mem_mb / 1024).toFixed(1)} / ${(g.mem_total_mb / 1024).toFixed(1)} GB · 利用率 ${Number(g.util || 0).toFixed(0)}%`
      : `利用率 ${Number(g.util || 0).toFixed(0)}%`;
    cards.push(renderQuotaCard(
      `${g.host || 'GPU'} · ${g.name || `GPU ${g.gpu ?? 0}`}`,
      g.state || `${vramPct.toFixed(0)}%`,
      vramPct,
      vramStr,
      'cpu'
    ));
  }

  // NAS & Infra disks
  const nasDisks = d.live_state?.hpc?.nas?.disks || [];
  for (const diskStr of nasDisks) {
    const [vol, rest] = String(diskStr).split('=');
    const pct = parsePercentFromText(diskStr);
    cards.push(renderQuotaCard(
      `NAS ${vol || ''}`.trim(),
      rest || diskStr,
      pct ?? 0,
      d.live_state?.hpc?.nas?.arch_done_count != null
        ? `归档完成 ${d.live_state.hpc.nas.arch_done_count} · 锁 ${d.live_state.hpc.nas.pull_locks || 0}`
        : '',
      'hardDrive'
    ));
  }

  const infraDisks = d.live_state?.infra?.disks || {};
  for (const [mount, info] of Object.entries(infraDisks)) {
    const pct = parsePercentFromText(info);
    cards.push(renderQuotaCard(
      `中枢磁盘 ${mount}`,
      String(info),
      pct ?? 0,
      d.live_state?.infra?.mem ? `内存：${d.live_state.infra.mem}` : '',
      'hardDrive'
    ));
  }

  const codex = d.live_state?.raw?.models?.codex_sub;
  if (codex?.tunables) {
    const details = [`活跃槽位 ${codex.active ?? '?'} · 5h ${codex.last_5h ?? '?'} · 24h ${codex.last_24h ?? '?'}`];
    if (codex.can_launch === false) {
      const reason = Array.isArray(codex.blocked_by) ? codex.blocked_by.join('、') : codex.issue;
      details.push(`暂不可启动 ${reason || ''}`);
    }
    cards.push(renderGuardStatus('Codex', codex.tunables, details));
  }
  const uq = d.ultra_quota;
  if (uq?.available) {
    const details = [];
    if (uq.cooldown) details.push(`冷却中 · 至 ${uq.cooldown.until_str ?? '?'}`);
    if (uq.batch_pacing_sec != null) details.push(`批处理启动间隔 ${uq.batch_pacing_sec} 秒`);
    if (uq.cache_age_sec != null) details.push(`周额度缓存于 ${Math.floor(uq.cache_age_sec)} 秒前更新`);
    if (uq.tunables || details.length) cards.push(renderGuardStatus('Ultra', uq.tunables, details));
    for (const [lane, title] of [
      ['interactive', '交互'], ['batch', '批处理'], ['selftask', '自办'], ['xiaor_bg', '小r后台'], ['aggregate', '合计']
    ]) {
      const used = uq[`${lane}_5h`];
      const limit = uq[`${lane}_max_5h`];
      const day = uq[`${lane}_24h`];
      const dayLimit = uq[`${lane}_max_day`];
      if (lane === 'aggregate' && used == null && day == null) continue;
      const inflight = uq.inflight_by_lane?.[lane === 'xiaor_bg' ? 'xiaor-bg' : lane];
      const daily = limit === 0;
      const [count, cap] = daily ? [day, dayLimit] : [used, limit];
      const secondary = daily ? `5h：${used ?? '?'} / 不限` : `24h：${day ?? '?'} / ${dayLimit ?? '?'}`;
      cards.push(renderQuotaCard(
        `Ultra ${title}额度 (${daily ? '24h' : '5h'})`,
        `${count ?? '?'} / ${cap ?? '?'}`,
        cap > 0 && count != null ? (count / cap) * 100 : null,
        secondary + (inflight != null ? ' · 运行中 ' + inflight : ''),
        lane === 'interactive' ? 'bolt' : 'activity'
      ));
    }
  }

  if (!cards.length) {
    return `
      <div class="card">
        <div class="empty-state" style="padding:20px">
          <div class="empty-state-desc">暂无实时算力、存储或额度数据（单机模式下可按需接入采集器）</div>
        </div>
      </div>`;
  }
  return `<div class="grid-quota">${cards.join('')}</div>`;
}

function matchTargetForRegistry(entry, targets) {
  if (!targets || !targets.length) return null;
  const agentName = String(entry.agent || '').toLowerCase();
  const statusStr = String(entry.status || '');
  if (statusStr.includes('退役') || statusStr.includes('归档') || agentName.includes('退役')) return null;
  if (agentName.includes('router.app') || agentName.includes('memory-manager')) return null;
  if (agentName.includes('小r') || agentName.startsWith('router')) {
    return targets.find((t) => t.name === 'router') || null;
  }
  return targets.find((t) => agentName.includes(t.name.toLowerCase())) || null;
}

function renderAgentsSection(d) {
  const targets = d.targets_summary || [];
  const entries = d.agents_registry?.entries || [];

  // If registry has entries, render them enriched with live target state; otherwise fall back to targets_summary
  const cards = [];
  const matchedTargetNames = new Set();

  for (const entry of entries) {
    const matched = matchTargetForRegistry(entry, targets);
    if (matched) matchedTargetNames.add(matched.name);
    const agentLabel = String(entry.agent || '');
    const isRetired = agentLabel.includes('退役') || String(entry.status || '').includes('退役');
    const isXiaor = !isRetired && (matched?.name === 'router' || agentLabel.includes('小r'));
    const statusText = isRetired
      ? '已退役'
      : matched
        ? (matched.running ? '运行中' : matched.paused ? '已休眠' : '待命')
        : (entry.status || '在册');
    const dotCls = isRetired
      ? ''
      : matched
        ? (matched.running ? 'green pulse' : matched.paused ? 'amber' : '')
        : ((entry.status || '').includes('活跃') || (entry.status || '').includes('运行') ? 'green' : '');
    const pillCls = isRetired
      ? ''
      : (statusText === '运行中' || statusText === '活跃')
        ? 'green'
        : (statusText.includes('休眠') || statusText.includes('暂停'))
          ? 'amber'
          : '';
    const initials = agentLabel.replace(/[^\u4e00-\u9fa5a-zA-Z0-9]/g, '').slice(0, 2).toUpperCase() || 'AG';

    cards.push(`
      <div class="card card-interactive agent-card">
        <div class="agent-card-head">
          <div class="agent-avatar">
            ${isXiaor ? '<img src="/icons/avatar-64.png?v=20261209" alt="小r" />' : esc(initials)}
          </div>
          <div class="agent-info">
            <div class="agent-name">
              <span class="status-dot ${dotCls}"></span>
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(entry.agent || 'Agent')}</span>
            </div>
            <div class="agent-role" title="${esc(entry.role || '')}">${esc(entry.role || '—')}</div>
          </div>
          <span class="pill ${pillCls}">${esc(statusText)}</span>
        </div>
        <div class="agent-meta">
          ${entry.node ? `<span class="pill">${icon('server', 11)} ${esc(entry.node)}</span>` : ''}
          ${entry.model ? `<span class="pill accent">${esc(entry.model)}</span>` : ''}
          ${entry.entry ? `<span class="pill">${esc(entry.entry)}</span>` : ''}
        </div>
        <div class="agent-foot">
          <span>${esc(matched ? `${matched.sessions || 0} 段会话 · ${formatRelativeTime(matched.activity)}` : (entry.status || '全设备户口本'))}</span>
          ${matched ? `<button class="btn btn-xs" data-jump-chat="${esc(matched.name)}">${icon('messageSquare', 12)} 对话</button>` : ''}
        </div>
      </div>`);
  }

  // Append any live targets not present in registry
  for (const t of targets) {
    if (matchedTargetNames.has(t.name)) continue;
    const isXiaor = t.name === 'router';
    const dotCls = t.running ? 'green pulse' : t.paused ? 'amber' : '';
    const pillCls = t.running ? 'green' : t.paused ? 'amber' : '';
    const statusText = t.running ? '运行中' : t.paused ? '已休眠' : '待命';
    cards.push(`
      <div class="card card-interactive agent-card">
        <div class="agent-card-head">
          <div class="agent-avatar">
            ${isXiaor ? '<img src="/icons/avatar-64.png?v=20261209" alt="小r" />' : esc(t.name.slice(0, 2).toUpperCase())}
          </div>
          <div class="agent-info">
            <div class="agent-name">
              <span class="status-dot ${dotCls}"></span>
              <span>${esc(isXiaor ? '小r (router)' : t.name)}</span>
            </div>
            <div class="agent-role">${esc(t.pause_note || `${t.kind || 'agent'} 运行目标`)}</div>
          </div>
          <span class="pill ${pillCls}">${esc(statusText)}</span>
        </div>
        <div class="agent-meta">
          <span class="pill">${esc(t.kind || 'agent')}</span>
          ${t.sched ? `<span class="pill ${t.paused ? 'amber' : 'green'}">${t.paused ? '自动调度暂停' : '自动调度开启'}</span>` : ''}
        </div>
        <div class="agent-foot">
          <span>${esc(t.sessions || 0)} 段会话 · ${formatRelativeTime(t.activity)}</span>
          <button class="btn btn-xs" data-jump-chat="${esc(t.name)}">${icon('messageSquare', 12)} 对话</button>
        </div>
      </div>`);
  }

  if (!cards.length) {
    return `<div class="card"><div class="empty-state" style="padding:24px"><div class="empty-state-desc">未检测到已注册 Agent，可前往对话页或检查 AGENTS-REGISTRY.md</div></div></div>`;
  }
  return `<div class="grid-cards">${cards.join('')}</div>`;
}

function renderEvolveAlerts(alerts, count) {
  if (!alerts.length) return '';
  return `
    <section class="card" aria-label="自迭代与回滚告警" style="border-left:4px solid var(--red)">
      <div class="card-header"><div class="card-title">
        ${icon('alertTriangle', 16)} 自迭代与回滚告警 <span class="pill red">${esc(count)} 条未读</span>
      </div></div>
      <div class="feed-list">
        ${alerts.map((alert) => `
          <div class="feed-item">
            <div class="feed-item-main">
              <span class="pill ${alert.level === 'critical' ? 'red' : alert.level === 'warning' ? 'amber' : ''}">${esc(alert.level)}</span>
              <time datetime="${esc(alert.ts)}">${esc(alert.ts)}</time>
              <div class="feed-item-title">${esc(alert.title)}</div>
              <div style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(alert.body)}</div>
            </div>
            <button type="button" class="btn btn-sm" data-ack-alert="${esc(alert.id)}">知道了</button>
          </div>`).join('')}
      </div>
    </section>`;
}

function renderDecisionsCard(d) {
  const items = d.open_decisions?.items || [];
  const reviews = [
    ...(d.open_decisions?.pending_reviews || []),
    ...(d.live_state?.research?.open_reviews || []),
  ];
  const dedupReviews = [];
  const seen = new Set();
  for (const r of reviews) {
    const k = r.id || r.title;
    if (!seen.has(k)) {
      seen.add(k);
      dedupReviews.push(r);
    }
  }
  const total = items.length + dedupReviews.length;

  let body = '';
  if (!total) {
    body = `
      <div class="empty-state" style="padding:26px 12px">
        <div class="empty-state-icon">${icon('check', 20)}</div>
        <div class="empty-state-title">当前没有待拍板事项</div>
        <div class="empty-state-desc">所有决策与审批门控均已清零</div>
      </div>`;
  } else {
    const cleanMd = (s) => String(s || '').replace(/`/g, '').replace(/\*\*/g, '');
    body = `<div class="feed-list">
      ${items.map((it, idx) => `
        <div class="feed-item clickable" data-decision-idx="${idx}">
          <div class="feed-item-main">
            <div class="feed-item-title">${esc(cleanMd(it.title || `待决事项 #${it.index || idx + 1}`))}</div>
            <div class="feed-item-desc">${esc(cleanMd(it.question || it.options || ''))}</div>
          </div>
          <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px;flex-shrink:0">
            ${it.source ? `<span class="pill accent" style="max-width:160px;overflow:hidden;text-overflow:ellipsis">${esc(cleanMd(it.source))}</span>` : ''}
            ${it.age ? `<span style="font-size:11px;color:var(--text-tertiary)">${esc(it.age)}</span>` : ''}
          </div>
        </div>
      `).join('')}
      ${dedupReviews.map((rv) => `
        <div class="feed-item clickable" data-jump-chat="router">
          <div class="feed-item-main">
            <div class="feed-item-title">${esc(rv.title || rv.id || '待审 Gate')}</div>
            <div class="feed-item-desc">门控 ${esc(rv.gate || '-')} · 状态 ${esc(rv.status || 'pending')}</div>
          </div>
          <span class="pill amber">待审批</span>
        </div>
      `).join('')}
    </div>`;
  }

  return `
    <div class="card" id="ov-decisions-card">
      <div class="card-header">
        <div class="card-title">
          ${icon('listChecks', 16)} 待拍板事项清单 ${total ? `<span class="pill amber">${total}</span>` : ''}
          ${d.open_decisions?.updated_at ? `<span style="font-size:11px;font-weight:400;color:var(--text-tertiary)">更新：${formatRelativeTime(d.open_decisions.updated_at)}</span>` : ''}
        </div>
        ${d.open_decisions?.raw_md ? `<button class="btn btn-ghost btn-xs" id="ov-open-decisions-raw">查看原文 ${icon('chevronRight', 13)}</button>` : ''}
      </div>
      ${body}
    </div>`;
}

function renderRecentMailCard(d) {
  const rm = d.recent_mail || {};
  const msgs = rm.messages || [];

  let body = '';
  if (rm.enabled === false || rm.available === false) {
    body = `
      <div class="empty-state" style="padding:26px 12px">
        <div class="empty-state-icon">${icon('mail', 20)}</div>
        <div class="empty-state-title">共享通信面板未启用</div>
        <div class="empty-state-desc">前往「共享通信面板」查看 mcp_agent_mail 开启引导</div>
        <button class="btn btn-sm" data-jump-mail="">前往通信面板</button>
      </div>`;
  } else if (!msgs.length) {
    body = `
      <div class="empty-state" style="padding:26px 12px">
        <div class="empty-state-icon">${icon('mail', 20)}</div>
        <div class="empty-state-title">暂无最新跨机通信动态</div>
        <div class="empty-state-desc">小r、重型 Worker 与跨端 CLI 的协作线程将显示在这里</div>
      </div>`;
  } else {
    body = `<div class="feed-list">
      ${msgs.slice(0, 8).map((m) => `
        <div class="feed-item clickable" data-jump-mail="${esc(m.url || '/mail')}">
          <div class="feed-item-main">
            <div class="feed-item-title" style="display:flex;align-items:center;gap:6px">
              ${m.importance === 'high' || m.importance === 'urgent' ? '<span class="pill red">高优</span>' : ''}
              <span>${esc(m.subject || '(无主题)')}</span>
            </div>
            <div class="feed-item-desc">${esc(m.snippet || '')}</div>
            <div style="font-size:11px;color:var(--text-tertiary);margin-top:4px">
              ${esc(m.sender || 'unknown')} → ${esc((m.recipients || []).join(', ') || 'all')}
              ${m.project ? ` · ${esc(m.project)}` : ''}
            </div>
          </div>
          <span style="font-size:11px;color:var(--text-tertiary);white-space:nowrap">${formatRelativeTime(m.created_ts)}</span>
        </div>
      `).join('')}
    </div>`;
  }

  return `
    <div class="card">
      <div class="card-header">
        <div class="card-title">${icon('mail', 16)} 最新跨机通信动态</div>
        <button class="btn btn-ghost btn-xs" data-jump-mail="/mail">进入共享通信 ${icon('chevronRight', 13)}</button>
      </div>
      ${body}
    </div>`;
}

function render() {
  if (!container) return;
  if (!data) {
    container.innerHTML = `
      <div class="page-header">
        <div class="page-header-left">
          <h1 class="page-title">总览驾驶舱</h1>
          <div class="page-subtitle">正在读取集群实况与跨端同步状态…</div>
        </div>
      </div>
      <div class="page-scroll">
        <div class="empty-state"><span class="spinner"></span><div>加载中…</div></div>
      </div>`;
    return;
  }

  const d = data;
  const targets = d.targets_summary || [];
  const runningCount = targets.filter((t) => t.running).length;
  const pausedCount = targets.filter((t) => t.paused).length;
  const mem = d.mem_sync || {};
  const conflicts = mem.open_conflicts || [];
  const skills = d.skills_sync || {};
  const decisionsCount = (d.open_decisions?.items?.length || 0) + (d.live_state?.research?.open_reviews?.length || 0);
  const alerts = d.evolve?.unread_alerts || [];
  const alertCount = d.evolve?.unread_count ?? alerts.length;
  const services = d.live_state?.infra?.services || {};
  const beszelHosts = d.live_state?.infra?.beszel_hosts || [];

  // Sync sidebar badges
  setBadge('memory', conflicts.length > 0 ? conflicts.length : null, 'warn');
  setBadge('overview', decisionsCount + alertCount, alertCount ? 'warn' : '');
  setBadge('chat', runningCount > 0 ? 1 : null, 'dot');

  const memHealthPill = !mem.available
    ? '<span class="pill">未接入</span>'
    : conflicts.length > 0
      ? `<span class="pill red">${esc(conflicts.length)} 个冲突</span>`
      : mem.ok
        ? '<span class="pill green">同步健康</span>'
        : '<span class="pill amber">需关注</span>';

  const skillsHealthPill = !skills.available
    ? '<span class="pill">未接入</span>'
    : (skills.broken_links || 0) > 0
      ? `<span class="pill red">${esc(skills.broken_links)} 断链</span>`
      : '<span class="pill green">0 断链</span>';

  const svcEntries = Object.entries(services);
  const svcHealthy = svcEntries.filter(([, v]) => v === 'active' || v === 'running').length;
  const svcBad = svcEntries.filter(([, v]) => v !== 'active' && v !== 'running');
  const svcSummary = svcEntries.length
    ? (svcBad.length ? `异常服务：${svcBad.map(([k, v]) => `${k}(${v})`).join(', ')}` : `中枢服务 ${svcHealthy}/${svcEntries.length} 正常`)
    : '';
  const svcTooltip = svcEntries.map(([k, v]) => `${k}: ${v}`).join('\n');

  container.innerHTML = `
    <div class="page-header">
      <div class="page-header-left">
        <h1 class="page-title">
          总览驾驶舱
          <span class="pill ${d.mode === 'cluster' ? 'accent' : ''}">${d.mode === 'cluster' ? '24/7 集群模式' : '单机模式'}</span>
        </h1>
        <div class="page-subtitle" title="${esc(svcTooltip)}">
          实况更新：${esc(d.live_state?.updated_str || formatRelativeTime(d.updated_at))}${svcSummary ? ` · ${esc(svcSummary)}` : ''}
        </div>
      </div>
      <div class="page-actions">
        <button class="btn btn-sm" id="ov-btn-chat">${icon('messageSquare', 14)} 找小r 对话</button>
        <button class="btn btn-sm btn-primary" id="ov-btn-refresh" ${loading ? 'disabled' : ''}>
          ${loading ? '<span class="spinner"></span>' : icon('refresh', 14)} 刷新实况
        </button>
      </div>
    </div>

    <div class="page-scroll">
      <div class="page-container">
        ${renderEvolveAlerts(alerts, alertCount)}
        <!-- Top KPI & Health Badges -->
        <div class="grid-kpi">
          <div class="card card-interactive kpi-card" data-jump-chat="router" style="cursor:pointer">
            <div class="kpi-top">
              <span>运行中目标 / 节点</span>
              ${runningCount > 0 ? '<span class="pill green">活跃</span>' : '<span class="pill">待命</span>'}
            </div>
            <div class="kpi-val">${runningCount} <span style="font-size:13px;font-weight:500;color:var(--text-tertiary)">/ ${targets.length}</span></div>
            <div class="kpi-sub">
              <span>${pausedCount ? `${pausedCount} 个 Worker 已 PAUSE` : '全部调度正常'}</span>
              <span>${beszelHosts.length ? `${beszelHosts.filter((h) => h.status === 'up').length}/${beszelHosts.length} 主机在线` : ''}</span>
            </div>
          </div>

          <div class="card card-interactive kpi-card" data-jump-memory="${conflicts.length ? '__conflicts__' : ''}" style="cursor:pointer">
            <div class="kpi-top">
              <span>mem-sync 共享记忆</span>
              ${memHealthPill}
            </div>
            <div class="kpi-val" style="font-size:17px">${esc(mem.last_state || (mem.available ? 'synced' : '未启用'))}</div>
            <div class="kpi-sub">
              <span class="mono">${esc(mem.head ? `@${mem.head}` : '—')} · ${formatRelativeTime(mem.last_sync_str)}</span>
              ${mem.available ? `<button class="btn btn-xs" id="ov-sync-mem" type="button">同步</button>` : ''}
            </div>
          </div>

          <div class="card card-interactive kpi-card" data-jump-tab="skills" style="cursor:pointer">
            <div class="kpi-top">
              <span>skills-hub 中央技能</span>
              ${skillsHealthPill}
            </div>
            <div class="kpi-val">${esc(skills.skills_count ?? '—')} <span style="font-size:13px;font-weight:500;color:var(--text-tertiary)">项技能</span></div>
            <div class="kpi-sub">
              <span class="mono">${esc(skills.head ? `@${skills.head}` : '—')} · ${esc(skills.targets_count ?? 0)} 个分发目标</span>
              <span>点击管理</span>
            </div>
          </div>

          <div class="card card-interactive kpi-card" id="ov-kpi-decisions" style="cursor:pointer">
            <div class="kpi-top">
              <span>待拍板事项</span>
              ${decisionsCount > 0 ? `<span class="pill amber">${esc(decisionsCount)} 项待定</span>` : '<span class="pill green">已清零</span>'}
            </div>
            <div class="kpi-val">${esc(decisionsCount)}</div>
            <div class="kpi-sub">
              <span>OPEN-DECISIONS &amp; 审批门控</span>
              <span>查看清单 ↓</span>
            </div>
          </div>
        </div>

        <!-- Compute / NAS / Ultra Quotas -->
        <div>
          <div class="section-heading">
            <div class="section-title">${icon('activity', 14)} 集群算力 · 存储 · 模型额度</div>
          </div>
          ${renderQuotasSection(d)}
        </div>

        <!-- Agent Registry Cards -->
        <div>
          <div class="section-heading">
            <div class="section-title">${icon('shield', 14)} 全设备 Agent 户口本</div>
            <span style="font-size:11.5px;color:var(--text-tertiary)">单一真相：AGENTS-REGISTRY.md + agentctl 实况</span>
          </div>
          ${renderAgentsSection(d)}
        </div>

        <!-- Decisions + Cross-Machine Mail Preview -->
        <div class="grid-2">
          ${renderDecisionsCard(d)}
          ${renderRecentMailCard(d)}
        </div>
      </div>
    </div>`;

  bindEvents();
}

function bindEvents() {
  if (!container) return;

  container.querySelectorAll('[data-ack-alert]').forEach((button) => {
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        await api.ackEvolveAlert(button.dataset.ackAlert);
        await load(false);
      } catch (err) {
        showToast(err.message || '确认告警失败', 'error');
        button.disabled = false;
      }
    });
  });

  container.querySelector('#ov-btn-refresh')?.addEventListener('click', () => load(true));
  container.querySelector('#ov-btn-chat')?.addEventListener('click', () => navigateTo('chat', { chatTarget: 'router' }));
  container.querySelector('#ov-open-decisions-raw')?.addEventListener('click', () => {
    openModal({
      title: 'OPEN-DECISIONS.md 原文',
      hideFooter: true,
      bodyHtml: `<div class="md-body">${renderMarkdown(data?.open_decisions?.raw_md || '（空）')}</div>`,
    });
  });

  container.querySelector('#ov-sync-mem')?.addEventListener('click', async (e) => {
    e.stopPropagation();
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = '同步中…';
    try {
      await api.syncMemory();
      showToast('mem-sync 同步完成', 'success');
      await load(false);
    } catch (err) {
      showToast(err.message || '同步失败', 'error');
      btn.disabled = false;
      btn.textContent = '同步';
    }
  });

  container.querySelectorAll('[data-jump-chat]').forEach((el) => {
    el.addEventListener('click', (e) => {
      e.stopPropagation();
      navigateTo('chat', { chatTarget: el.getAttribute('data-jump-chat') || 'router' });
    });
  });

  container.querySelectorAll('[data-jump-mail]').forEach((el) => {
    el.addEventListener('click', () => {
      let mailUrl = '/mail';
      try {
        const url = new URL(el.getAttribute('data-jump-mail'), window.location.origin);
        if (url.origin === window.location.origin && (url.pathname === '/mail' || url.pathname.startsWith('/mail/'))) {
          mailUrl = url.pathname + url.search + url.hash;
        }
      } catch {}
      navigateTo('mail', { mailUrl });
    });
  });

  container.querySelectorAll('[data-jump-memory]').forEach((el) => {
    el.addEventListener('click', () => {
      const target = el.getAttribute('data-jump-memory');
      if (target === '__conflicts__') navigateTo('memory', { memoryView: 'conflicts' });
      else navigateTo('memory', { memoryFile: target || null, memoryView: 'files' });
    });
  });

  container.querySelector('#ov-kpi-decisions')?.addEventListener('click', () => {
    const target = container.querySelector('#ov-decisions-card');
    if (target) {
      target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      target.classList.remove('card-flash');
      void target.offsetWidth;
      target.classList.add('card-flash');
    } else {
      navigateTo('patrol');
    }
  });

  container.querySelectorAll('[data-jump-tab]').forEach((el) => {
    el.addEventListener('click', () => navigateTo(el.getAttribute('data-jump-tab')));
  });

  container.querySelectorAll('[data-decision-idx]').forEach((el) => {
    el.addEventListener('click', () => {
      const idx = Number(el.getAttribute('data-decision-idx'));
      const item = data?.open_decisions?.items?.[idx];
      if (!item) return;
      const cleanTitle = String(item.title || '待拍板事项').replace(/`/g, '').replace(/\*\*/g, '').trim();
      openModal({
        title: cleanTitle,
        confirmText: '去和小r 拍板',
        bodyHtml: `
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            ${item.source ? `<span class="pill accent">来源：${esc(String(item.source).replace(/`/g, ''))}</span>` : ''}
            ${item.age ? `<span class="pill">等待：${esc(item.age)}</span>` : ''}
          </div>
          ${item.question ? `<div class="form-field"><div class="form-label">待决问题</div><div class="md-body" style="font-size:13px">${renderMarkdown(item.question)}</div></div>` : ''}
          ${item.options ? `<div class="form-field"><div class="form-label">建议选项</div><div class="md-body" style="font-size:13px;color:var(--text-secondary)">${renderMarkdown(item.options)}</div></div>` : ''}
        `,
        onConfirm: () => {
          navigateTo('chat', {
            chatTarget: 'router',
            chatDraft: `关于待拍板第 ${item.index || idx + 1} 项「${cleanTitle}」，我的决定是：`,
          });
        },
      });
    });
  });
}

export async function load(fresh = false) {
  const sequence = ++loadSequence;
  loading = true;
  if (data) render();
  try {
    const next = fresh ? await api.refreshOverview() : await api.getOverview(false);
    if (sequence !== loadSequence) return;
    data = next;
    state.overview = data;
  } catch (err) {
    if (sequence !== loadSequence) return;
    showToast(`总览加载失败：${err.message}`, 'error');
    if (!data) {
      container.innerHTML = `
        <div class="page-header">
          <div class="page-header-left"><h1 class="page-title">总览驾驶舱</h1></div>
          <div class="page-actions"><button class="btn btn-sm" id="ov-retry">重试</button></div>
        </div>
        <div class="page-scroll">
          <div class="empty-state">
            <div class="empty-state-icon">${icon('alertTriangle', 22)}</div>
            <div class="empty-state-title">无法获取总览实况</div>
            <div class="empty-state-desc">${esc(err.message)}</div>
          </div>
        </div>`;
      container.querySelector('#ov-retry')?.addEventListener('click', () => load(false));
      loading = false;
      return;
    }
  }
  loading = false;
  render();
}

export function initOverview(el) {
  container = el;
  render();
}

export function onActivateOverview() {
  load(false);
}
