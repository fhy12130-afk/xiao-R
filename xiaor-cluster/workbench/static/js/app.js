import { api } from './api.js';
import { icon, hydrateIcons } from './icons.js';
import { state, on } from './state.js';
import { showToast, lsGet, lsSet } from './utils.js';

import { initOverview, onActivateOverview } from './tabs/overview.js';
import { initChat, onActivateChat } from './tabs/chat.js?v=20261219b';
import { initMail, onActivateMail } from './tabs/mail.js';
import { initMemory, onActivateMemory } from './tabs/memory.js';
import { initSkills, onActivateSkills } from './tabs/skills.js';
import { initPatrol, onActivatePatrol } from './tabs/patrol.js';

const TABS = {
  overview: { title: '总览驾驶舱', init: initOverview, onActivate: onActivateOverview },
  chat:     { title: '对话与 Worker', init: initChat, onActivate: onActivateChat },
  mail:     { title: '共享通信面板', init: initMail, onActivate: onActivateMail },
  memory:   { title: '共享记忆中心', init: initMemory, onActivate: onActivateMemory },
  skills:   { title: 'Skills & MCP 中心', init: initSkills, onActivate: onActivateSkills },
  patrol:   { title: '唤醒与巡检中心', init: initPatrol, onActivate: onActivatePatrol },
};

const TAB_KEYS = Object.keys(TABS);
let deferredInstallPrompt = null;

function applyTheme(theme) {
  state.theme = theme;
  document.documentElement.classList.add('theme-switching');
  document.documentElement.setAttribute('data-theme', theme);
  void document.documentElement.offsetHeight;
  document.documentElement.classList.remove('theme-switching');
  try { localStorage.setItem('xiaor.theme', theme); } catch {}

  const iconEl = document.getElementById('theme-icon');
  const labelEl = document.getElementById('theme-label');
  if (iconEl) iconEl.innerHTML = icon(theme === 'dark' ? 'sun' : 'moon', 16);
  if (labelEl) labelEl.textContent = theme === 'dark' ? '浅色外观' : '深色外观';
}

function closeMobileNav() {
  document.getElementById('nav-rail')?.classList.remove('mobile-open');
  document.getElementById('nav-backdrop')?.classList.add('hidden');
}

function activateTab(tabName, updateHash = true) {
  const key = TABS[tabName] ? tabName : 'overview';
  state.activeTab = key;

  document.querySelectorAll('#nav-tabs .nav-item').forEach((btn) => {
    const active = btn.getAttribute('data-tab') === key;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });

  document.querySelectorAll('#tab-viewport .tab-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.getAttribute('data-panel') === key);
  });

  const mobileTitle = document.getElementById('mobile-tab-title');
  if (mobileTitle) mobileTitle.textContent = TABS[key].title;
  document.title = `${TABS[key].title} · 小r 集群工作台`;

  if (updateHash && window.location.hash !== `#${key}`) {
    history.replaceState(null, '', `#${key}`);
  }

  closeMobileNav();
  TABS[key].onActivate?.();
}

async function checkHealth() {
  const dot = document.getElementById('conn-dot');
  const text = document.getElementById('conn-text');
  const modeLabel = document.getElementById('hub-mode-label');

  try {
    const h = await api.health();
    state.connected = true;
    state.health = h;
    if (dot && dot.className !== 'status-dot green online') {
      dot.className = 'status-dot green online';
    }
    const modeText = h.mode === 'cluster' ? '24/7 集群中枢' : 'WSL2 单机中枢';
    const nextText = `在线 · v${h.version || '1.0'}`;
    if (text && text.textContent !== nextText) text.textContent = nextText;
    if (modeLabel && modeLabel.textContent !== modeText) modeLabel.textContent = modeText;
  } catch {
    state.connected = false;
    if (dot && dot.className !== 'status-dot red') dot.className = 'status-dot red';
    if (text && text.textContent !== '中枢离线') text.textContent = '中枢离线';
  }
}

function syncWindowActivity() {
  const root = document.documentElement;
  const hidden = document.hidden;
  const inactive = hidden || (typeof document.hasFocus === 'function' && !document.hasFocus());
  root.classList.toggle('is-window-hidden', hidden);
  root.classList.toggle('is-window-inactive', inactive);
}

function setupPWA() {
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
  }

  const installBtn = document.getElementById('btn-install-pwa');
  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    installBtn?.classList.remove('hidden');
  });

  window.addEventListener('appinstalled', () => {
    deferredInstallPrompt = null;
    installBtn?.classList.add('hidden');
    showToast('已安装为桌面独立应用', 'success');
  });

  installBtn?.addEventListener('click', async () => {
    if (!deferredInstallPrompt) return;
    deferredInstallPrompt.prompt();
    const { outcome } = await deferredInstallPrompt.userChoice;
    if (outcome === 'accepted') {
      installBtn.classList.add('hidden');
    }
    deferredInstallPrompt = null;
  });
}

function bootstrap() {
  hydrateIcons(document);

  // Hydrate shell buttons
  const collapseBtn = document.getElementById('btn-collapse-nav');
  if (collapseBtn) collapseBtn.innerHTML = icon('panelLeft', 15);
  const mobileMenuBtn = document.getElementById('btn-mobile-menu');
  if (mobileMenuBtn) mobileMenuBtn.innerHTML = icon('menu', 18);
  const mobileRefreshBtn = document.getElementById('btn-mobile-refresh');
  if (mobileRefreshBtn) mobileRefreshBtn.innerHTML = icon('refresh', 16);

  // Restore sidebar collapsed state
  const rail = document.getElementById('nav-rail');
  if (lsGet('xiaor.navCollapsed', false)) {
    rail?.classList.add('collapsed');
  }
  collapseBtn?.addEventListener('click', () => {
    const collapsed = rail?.classList.toggle('collapsed');
    lsSet('xiaor.navCollapsed', !!collapsed);
  });

  // Mobile drawer
  const backdrop = document.getElementById('nav-backdrop');
  mobileMenuBtn?.addEventListener('click', () => {
    rail?.classList.add('mobile-open');
    backdrop?.classList.remove('hidden');
  });
  backdrop?.addEventListener('click', closeMobileNav);
  mobileRefreshBtn?.addEventListener('click', () => {
    TABS[state.activeTab]?.onActivate?.();
  });

  // Theme toggle
  applyTheme(state.theme);
  document.getElementById('btn-theme-toggle')?.addEventListener('click', () => {
    applyTheme(state.theme === 'dark' ? 'light' : 'dark');
  });

  // Tab navigation clicks
  document.querySelectorAll('#nav-tabs .nav-item').forEach((btn) => {
    btn.addEventListener('click', () => activateTab(btn.getAttribute('data-tab')));
  });

  // Cross-tab navigate events
  on('navigate', ({ tab }) => activateTab(tab));

  // Hash navigation
  window.addEventListener('hashchange', () => {
    const h = window.location.hash.replace(/^#/, '');
    if (TABS[h] && h !== state.activeTab) activateTab(h, false);
  });

  // Keyboard shortcuts Alt+1..6
  document.addEventListener('keydown', (e) => {
    if (e.altKey && !e.ctrlKey && !e.metaKey && e.key >= '1' && e.key <= '6') {
      const idx = Number(e.key) - 1;
      if (TAB_KEYS[idx]) {
        e.preventDefault();
        activateTab(TAB_KEYS[idx]);
      }
    }
  });

  // Initialize all 6 tab panels
  for (const [key, def] of Object.entries(TABS)) {
    const el = document.getElementById(`panel-${key}`);
    if (el) def.init(el);
  }

  setupPWA();
  syncWindowActivity();
  let healthTimer = null;
  const startHealthTimer = () => {
    if (healthTimer || document.hidden) return;
    healthTimer = setInterval(() => {
      if (!document.hidden) checkHealth();
    }, 45000);
  };
  const stopHealthTimer = () => {
    if (!healthTimer) return;
    clearInterval(healthTimer);
    healthTimer = null;
  };
  window.addEventListener('focus', syncWindowActivity);
  window.addEventListener('blur', syncWindowActivity);
  document.addEventListener('visibilitychange', () => {
    syncWindowActivity();
    if (document.hidden) {
      stopHealthTimer();
    } else {
      checkHealth();
      startHealthTimer();
    }
  });
  checkHealth();
  startHealthTimer();

  const initialHash = window.location.hash.replace(/^#/, '');
  activateTab(TABS[initialHash] ? initialHash : 'overview', false);
}

bootstrap();
