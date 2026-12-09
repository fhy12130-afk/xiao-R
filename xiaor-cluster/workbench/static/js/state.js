/**
 * Lightweight Pub/Sub application state shared across the 6 workbench tabs.
 */
const listeners = new Map();

export const state = {
  activeTab: 'overview',
  connected: false,
  health: null,
  theme: document.documentElement.getAttribute('data-theme') || 'light',
  overview: null,
  targets: [],
  pendingMailUrl: null,
  pendingChatTarget: null,
  pendingChatDraft: null,
  pendingMemoryFile: null,
  pendingMemoryView: null, // 'files' | 'conflicts'
};

export function emit(topic, payload) {
  const set = listeners.get(topic);
  if (!set) return;
  for (const fn of set) {
    try {
      fn(payload);
    } catch (err) {
      console.error(`[state] listener error for ${topic}:`, err);
    }
  }
}

export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
  return () => listeners.get(topic)?.delete(fn);
}

/** Cross-tab navigation helper */
export function navigateTo(tab, opts = {}) {
  if (opts.mailUrl) state.pendingMailUrl = opts.mailUrl;
  if (opts.chatTarget) state.pendingChatTarget = opts.chatTarget;
  if (opts.chatDraft) state.pendingChatDraft = opts.chatDraft;
  if (opts.memoryFile) state.pendingMemoryFile = opts.memoryFile;
  if (opts.memoryView) state.pendingMemoryView = opts.memoryView;
  emit('navigate', { tab, opts });
}

export function setBadge(tab, value, variant = '') {
  const el = document.getElementById(`badge-${tab}`);
  if (!el) return;
  if (!value) {
    el.classList.add('hidden');
    el.textContent = '';
    return;
  }
  el.classList.remove('hidden', 'warn', 'dot');
  if (variant === 'dot') {
    el.classList.add('dot');
    el.textContent = '';
  } else {
    if (variant) el.classList.add(variant);
    el.textContent = String(value);
  }
}
