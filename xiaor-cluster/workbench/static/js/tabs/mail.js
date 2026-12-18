import { api } from '../api.js';
import { icon } from '../icons.js';
import { state } from '../state.js';
import { esc, showToast, openModal, copyText } from '../utils.js';

let container = null;
let statusData = null;
let currentSrc = '/mail';
let iframeMounted = false;

function buildGuideHtml(st) {
  const guidance = st?.guidance || '当前环境未启用或暂未连上开源 mcp_agent_mail 服务。单机 WSL2 用户可按需跳过此模块，或在启用 agent-mail 用户服务后点击重新检测。';
  return `
    <div style="height:100%;display:flex;align-items:center;justify-content:center;padding:24px;overflow-y:auto">
      <div class="card" style="max-width:560px;width:100%;padding:26px 28px;display:flex;flex-direction:column;gap:14px">
        <div style="display:flex;align-items:center;gap:12px">
          <div class="empty-state-icon" style="background:var(--accent-soft);color:var(--accent)">${icon('mail', 22)}</div>
          <div>
            <div style="font-size:15.5px;font-weight:650">共享通信面板（mcp_agent_mail）未就绪</div>
            <div style="font-size:12px;color:var(--text-tertiary)">原生开源跨机 Agent 协作总线 · 可选模块</div>
          </div>
        </div>
        <div style="font-size:13px;color:var(--text-secondary);line-height:1.65;white-space:pre-wrap">${esc(guidance)}</div>
        <div class="md-code-wrap" style="margin:0">
          <div class="md-code-head"><span>启用指引（中枢或 WSL2）</span></div>
          <pre><code># 1. 启动本机 mcp_agent_mail 用户服务（监听 127.0.0.1:8765）
systemctl --user enable --now xiaor-agent-mail.service

# 2. 确认工作台环境变量已配置 AGENT_MAIL_URL=http://127.0.0.1:8765
# 3. 回到此页点击「重新检测」即可同域内嵌原生面板</code></pre>
        </div>
        <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:4px">
          <button type="button" class="btn btn-sm" id="mail-guide-identities">${icon('shield', 14)} 查看接入规范</button>
          <button type="button" class="btn btn-sm btn-primary" id="mail-guide-retry">${icon('refresh', 14)} 重新检测连接</button>
        </div>
      </div>
    </div>`;
}

function renderShell() {
  container.innerHTML = `
    <div class="mail-layout">
      <div class="mail-toolbar">
        <div style="display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap">
          <span style="font-weight:650;font-size:14px;display:inline-flex;align-items:center;gap:7px">
            ${icon('mail', 16)} 共享通信面板
          </span>
          <span class="pill" id="mail-status-pill">检测中…</span>
          <span class="mono" id="mail-path-pill" style="font-size:11.5px;color:var(--text-tertiary)">/mail</span>
        </div>
        <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">
          <button type="button" class="btn btn-sm" id="mail-btn-identities" title="查看集群成员身份、防套娃规矩与 MCP 接入配置">
            ${icon('shield', 14)} 成员与接入配置
          </button>
          <button type="button" class="btn btn-sm" id="mail-btn-home" title="回到通信面板首页">首页</button>
          <button type="button" class="btn btn-sm" id="mail-btn-reload" title="刷新内嵌面板">
            ${icon('refresh', 14)} 刷新
          </button>
          <a class="btn btn-sm" id="mail-btn-ext" href="/mail" target="_blank" rel="noopener noreferrer" title="在新标签页打开原生 mcp_agent_mail">
            ${icon('externalLink', 14)} 新窗口打开
          </a>
        </div>
      </div>
      <div class="mail-frame-wrap" id="mail-frame-wrap"></div>
    </div>`;

  container.querySelector('#mail-btn-reload')?.addEventListener('click', () => {
    const iframe = container.querySelector('#mail-iframe');
    if (iframe) {
      try {
        iframe.contentWindow.location.reload();
      } catch {
        iframe.src = currentSrc;
      }
    } else {
      checkAndMount(true);
    }
  });

  container.querySelector('#mail-btn-home')?.addEventListener('click', () => {
    const base = statusData?.ui_url || '/mail';
    navigateIframe(base);
  });

  container.querySelector('#mail-btn-identities')?.addEventListener('click', openIdentitiesModal);
}

function updateToolbar() {
  const pill = container?.querySelector('#mail-status-pill');
  const pathEl = container?.querySelector('#mail-path-pill');
  const ext = container?.querySelector('#mail-btn-ext');
  if (pathEl) pathEl.textContent = currentSrc;
  if (ext) ext.setAttribute('href', currentSrc);
  if (!pill) return;

  if (!statusData) {
    pill.className = 'pill';
    pill.textContent = '检测中…';
  } else if (statusData.enabled && statusData.reachable) {
    pill.className = 'pill green';
    const parts = ['已连接'];
    if (statusData.projects_count > 0) parts.push(`${statusData.projects_count} 项目`);
    if (statusData.agents_count > 0) parts.push(`${statusData.agents_count} 成员`);
    if (statusData.recent_count > 0) parts.push(`${statusData.recent_count} 条消息`);
    pill.textContent = parts.join(' · ');
  } else {
    pill.className = 'pill amber';
    pill.textContent = statusData.enabled ? '服务不可达' : '模块未启用';
  }
}

function optimizeMailIframe(iframe) {
  try {
    const doc = iframe?.contentDocument;
    if (!doc || doc.getElementById('xiaor-mail-perf-patch')) return;
    const style = doc.createElement('style');
    style.id = 'xiaor-mail-perf-patch';
    // Upstream mcp_agent_mail runs infinite background-position/blur animations
    // (animate-gradient-x / animate-shimmer / float / pulse) that burn ~30% CPU
    // in WebKit even while idle. Disable decorative loops without modifying upstream.
    style.textContent = `
      .float,
      .badge-pulse,
      .text-shimmer,
      .animate-gradient-x,
      .animate-shimmer,
      .animate-bounce-slow,
      .animate-pulse,
      .animate-ping,
      .animate-bounce,
      [class*="shimmer"],
      [class*="spotlight"] {
        animation: none !important;
      }
    `;
    (doc.head || doc.documentElement)?.appendChild(style);
  } catch {
    // Ignore transient navigation or cross-origin frames.
  }
}

function navigateIframe(url) {
  // Ensure same-origin relative path
  const safeUrl = (url && url.startsWith('/')) ? url : (statusData?.ui_url || '/mail');
  currentSrc = safeUrl;
  updateToolbar();
  const iframe = container?.querySelector('#mail-iframe');
  if (iframe) {
    iframe.src = safeUrl;
  }
}

async function checkAndMount(force = false) {
  try {
    statusData = await api.getMailStatus();
  } catch (err) {
    statusData = { enabled: false, reachable: false, guidance: err.message };
  }
  updateToolbar();

  const wrap = container?.querySelector('#mail-frame-wrap');
  if (!wrap) return;

  if (statusData.enabled && statusData.reachable) {
    const desired = state.pendingMailUrl || currentSrc || statusData.ui_url || '/mail';
    state.pendingMailUrl = null;
    if (!iframeMounted || force) {
      currentSrc = desired.startsWith('/') ? desired : (statusData.ui_url || '/mail');
      wrap.innerHTML = `<iframe id="mail-iframe" class="mail-iframe" src="${esc(currentSrc)}" title="mcp_agent_mail 共享通信面板" allow="clipboard-write"></iframe>`;
      const iframe = wrap.querySelector('#mail-iframe');
      iframe?.addEventListener('load', () => optimizeMailIframe(iframe));
      iframeMounted = true;
      updateToolbar();
    } else if (desired !== currentSrc) {
      navigateIframe(desired);
    }
  } else {
    iframeMounted = false;
    wrap.innerHTML = buildGuideHtml(statusData);
    wrap.querySelector('#mail-guide-retry')?.addEventListener('click', () => checkAndMount(true));
    wrap.querySelector('#mail-guide-identities')?.addEventListener('click', openIdentitiesModal);
  }
}

async function openIdentitiesModal() {
  let info = null;
  try {
    info = await api.getMailIdentities();
  } catch (err) {
    showToast(`获取身份配置失败：${err.message}`, 'error');
    return;
  }

  const members = info.identities || info.members || info.agents || [];
  const rawPolicy = info.policy;
  const rules = (rawPolicy && typeof rawPolicy === 'object' && rawPolicy.summary)
    ? rawPolicy.summary
    : (typeof rawPolicy === 'string' ? rawPolicy : (info.rules || '允许跨装备只读互查交付与状态；禁止跨装备直接互相派发重活（重型调度一律经由小r 统筹）。'));
  const mcpUrl = `${window.location.origin}${statusData?.mcp_url || '/mcp/'}`;
  const rawSnippet = info.mcp_snippet || info.mcp_config;
  const snippet = rawSnippet
    ? (typeof rawSnippet === 'string' ? rawSnippet : JSON.stringify(rawSnippet, null, 2))
    : JSON.stringify({
        mcpServers: {
          'mcp-agent-mail': {
            type: 'http',
            url: mcpUrl,
          },
        },
      }, null, 2);

  openModal({
    title: '跨机通信成员与防套娃协作规范',
    hideFooter: true,
    bodyHtml: `
      <div style="padding:10px 12px;border-radius:var(--radius-sm);background:var(--accent-soft);border:1px solid var(--accent-border);font-size:12.5px">
        <b>协作红线：</b>${esc(Array.isArray(rules) ? rules.join('；') : rules)}
      </div>
      ${members.length ? `
        <div class="form-field">
          <div class="form-label">预留集群成员身份</div>
          <div style="display:flex;flex-direction:column;gap:6px">
            ${members.map((m) => `
              <div class="feed-item" style="padding:8px 10px">
                <div class="feed-item-main">
                  <div style="font-weight:600;font-size:12.5px">${esc(m.name || m.agent || m.id)}</div>
                  <div style="font-size:11.5px;color:var(--text-secondary)">${esc(m.role || m.description || '')}</div>
                </div>
                <div style="display:flex;gap:4px;flex-wrap:wrap;justify-content:flex-end">
                  ${m.scope || m.node ? `<span class="pill">${esc(m.scope || m.node)}</span>` : ''}
                  ${m.permissions ? `<span class="pill accent">${esc(m.permissions)}</span>` : ''}
                </div>
              </div>
            `).join('')}
          </div>
        </div>` : ''}
      <div class="form-field">
        <div style="display:flex;align-items:center;justify-content:space-between">
          <div class="form-label">MCP 接入示例（内网地址）</div>
          <button type="button" class="btn btn-xs" id="mail-copy-mcp">${icon('copy', 12)} 复制配置</button>
        </div>
        <pre style="margin:0;padding:10px;border-radius:var(--radius-sm);background:var(--bg-code);border:1px solid var(--border-subtle);font-size:11.5px;overflow:auto">${esc(snippet)}</pre>
      </div>`,
    onMount: (root) => {
      root.querySelector('#mail-copy-mcp')?.addEventListener('click', async () => {
        if (await copyText(snippet)) showToast('MCP 配置示例已复制', 'success');
      });
    },
  });
}

export function initMail(el) {
  container = el;
  renderShell();
}

export function onActivateMail() {
  if (!iframeMounted || state.pendingMailUrl) {
    checkAndMount(false);
  }
}
