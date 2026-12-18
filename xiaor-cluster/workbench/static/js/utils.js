import { icon } from './icons.js';

/** HTML escape for safe interpolation. */
export function esc(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** Configure marked.min.js safely and render Markdown with copyable code blocks. */
let markedConfigured = false;
function ensureMarked() {
  if (markedConfigured || typeof window.marked === 'undefined') return;
  markedConfigured = true;
  const renderer = new window.marked.Renderer();

  // Disable raw HTML injection inside markdown by escaping it
  renderer.html = (token) => {
    const raw = typeof token === 'string' ? token : (token?.text || token?.raw || '');
    return esc(raw);
  };

  renderer.link = (token) => {
    const href = typeof token === 'string' ? token : (token?.href || '');
    const text = typeof token === 'string' ? token : (token?.text || href);
    const safeHref = /^(https?:|mailto:|\/|#)/i.test(href) ? href : '#';
    const ext = /^https?:/i.test(safeHref) ? ' target="_blank" rel="noopener noreferrer"' : '';
    return `<a href="${esc(safeHref)}"${ext}>${esc(text)}</a>`;
  };

  renderer.image = (token) => {
    const href = typeof token === 'string' ? token : (token?.href || '');
    const text = typeof token === 'string' ? '' : (token?.text || '');
    if (stickerUrls.has(href)) {
      return `<img class="chat-sticker" src="${esc(href)}" alt="${esc(text || '小r表情')}" loading="lazy" />`;
    }
    const safeHref = /^(https?:|\/)/i.test(href) ? href : '';
    if (!safeHref) return esc(text);
    return `<img class="md-img" src="${esc(safeHref)}" alt="${esc(text)}" loading="lazy" />`;
  };

  renderer.code = (token) => {
    const codeText = typeof token === 'string' ? token : (token?.text || '');
    const lang = (typeof token === 'object' ? (token?.lang || '') : '').trim();
    const encoded = encodeURIComponent(codeText);
    return `
      <div class="md-code-wrap">
        <div class="md-code-head">
          <span>${esc(lang || 'text')}</span>
          <button type="button" class="btn btn-ghost btn-xs" data-copy-code="${encoded}">
            ${icon('copy', 12)} <span>复制</span>
          </button>
        </div>
        <pre><code>${esc(codeText)}</code></pre>
      </div>`;
  };

  const origTable = window.marked.Renderer.prototype.table;
  renderer.table = function (...args) {
    return `<div class="md-table-wrap">${origTable.apply(this, args)}</div>`;
  };

  window.marked.setOptions({
    gfm: true,
    breaks: true,
    renderer,
  });
}

// Resolve the same manifest as the WeChat sender before the first Markdown render.
const stickerFiles = new Map();
const stickerUrls = new Set();
try {
  const response = await fetch('/stickers/manifest.json', { signal: AbortSignal.timeout(3000) });
  if (response.ok) {
    const manifest = await response.json();
    const items = Array.isArray(manifest) ? manifest : manifest.stickers;
    for (const item of Array.isArray(items) ? items : []) {
      const id = String(item?.id || '').trim().toLowerCase();
      const file = String(item?.file || `${id}.png`).trim();
      if (!/^[a-z0-9_-]{1,32}$/.test(id) || /[\/\\\u0000-\u001f]/.test(file) || file.includes('..')) continue;
      // Markdown treats parentheses as URL delimiters even after encodeURIComponent.
      const url = '/stickers/' + encodeURIComponent(file).replace(/\(/g, '%28').replace(/\)/g, '%29');
      stickerFiles.set(id, url);
      stickerUrls.add(url);
    }
  }
} catch {
  // Keep the original text token when the manifest is unavailable.
}

function expandStickerTokens(raw) {
  const parts = String(raw).split(/(```[\s\S]*?```|`[^`\n]+`)/g);
  return parts.map((seg, idx) => {
    if (idx % 2 === 1) return seg;
    return seg.replace(/\[STICKER\s*[:：]\s*([a-z0-9_-]{1,32})\s*\]/gi, (token, id) => {
      const clean = id.toLowerCase();
      const url = stickerFiles.get(clean);
      return url ? `\n\n![小r表情:${clean}](${url})\n\n` : token;
    });
  }).join('');
}

const MD_CACHE_MAX = 256;
const MD_CACHE_MAX_LEN = 100000;
const mdRenderCache = new Map();

export function renderMarkdown(md) {
  if (!md) return '';
  const src = String(md);
  if (src.length <= MD_CACHE_MAX_LEN && mdRenderCache.has(src)) {
    const cached = mdRenderCache.get(src);
    mdRenderCache.delete(src);
    mdRenderCache.set(src, cached);
    return cached;
  }
  ensureMarked();
  const prepared = expandStickerTokens(src);
  let out;
  if (typeof window.marked === 'undefined') {
    out = `<pre style="white-space:pre-wrap">${esc(src)}</pre>`;
  } else {
    try {
      out = window.marked.parse(prepared);
    } catch {
      out = `<pre style="white-space:pre-wrap">${esc(src)}</pre>`;
    }
  }
  if (src.length <= MD_CACHE_MAX_LEN) {
    if (mdRenderCache.size >= MD_CACHE_MAX) {
      mdRenderCache.delete(mdRenderCache.keys().next().value);
    }
    mdRenderCache.set(src, out);
  }
  return out;
}

/** Format unix timestamp (seconds or ms) or ISO string to relative Chinese label. */
export function formatRelativeTime(input) {
  if (!input) return '—';
  let ms;
  if (typeof input === 'number') {
    ms = input > 1e12 ? input : input * 1000;
  } else {
    let s = String(input).trim();
    // SQLite/Python utcnow() ISO strings with microseconds and no timezone are UTC
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+$/.test(s)) {
      s += 'Z';
    }
    const parsed = Date.parse(s);
    if (Number.isNaN(parsed)) return '无效时间';
    ms = parsed;
  }
  const diffSec = Math.floor((Date.now() - ms) / 1000);
  if (diffSec < 0) {
    const future = Math.abs(diffSec);
    if (future < 60) return `${future} 秒后`;
    if (future < 3600) return `${Math.floor(future / 60)} 分钟后`;
    if (future < 86400) return `${Math.floor(future / 3600)} 小时后`;
    return `${Math.floor(future / 86400)} 天后`;
  }
  if (diffSec < 45) return '刚刚';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
  if (diffSec < 86400 * 7) return `${Math.floor(diffSec / 86400)} 天前`;
  const d = new Date(ms);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}`;
}

export function formatShortDateTime(input) {
  if (!input) return '—';
  let ms;
  if (typeof input === 'number') ms = input > 1e12 ? input : input * 1000;
  else {
    const parsed = Date.parse(input);
    if (Number.isNaN(parsed)) return '无效时间';
    ms = parsed;
  }
  const d = new Date(ms);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}`;
}

export function formatTokens(n) {
  n = Number(n);
  if (!n || n <= 0) return '0';
  if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

export function formatBytes(bytes) {
  bytes = Number(bytes);
  if (!bytes || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function debounce(fn, delay = 240) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), delay);
  };
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {}
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    return true;
  } catch {
    return false;
  }
}

/** Global Toast notification */
export function showToast(message, type = 'info', duration = 3200) {
  const root = document.getElementById('toast-root');
  if (!root) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  const iconName = type === 'success' ? 'check' : type === 'error' ? 'alertTriangle' : type === 'warn' ? 'alertTriangle' : 'sparkles';
  el.innerHTML = `${icon(iconName, 15)}<span>${esc(message)}</span>`;
  root.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(6px)';
    el.style.transition = 'opacity 180ms, transform 180ms';
    setTimeout(() => el.remove(), 200);
  }, duration);
}

/** Reusable Modal dialog */
export function openModal({ title, bodyHtml, confirmText = '确定', cancelText = '取消', danger = false, hideFooter = false, onMount, onConfirm }) {
  const root = document.getElementById('modal-root');
  if (!root) return () => {};

  root.innerHTML = `
    <div class="modal-card">
      <div class="modal-head">
        <span>${esc(title)}</span>
        <button type="button" class="icon-btn subtle" data-modal-close aria-label="关闭">${icon('x', 16)}</button>
      </div>
      <div class="modal-body">${bodyHtml}</div>
      ${hideFooter ? '' : `
      <div class="modal-foot">
        <button type="button" class="btn" data-modal-close>${esc(cancelText)}</button>
        <button type="button" class="btn ${danger ? 'btn-danger' : 'btn-primary'}" data-modal-confirm>${esc(confirmText)}</button>
      </div>`}
    </div>`;

  root.classList.remove('hidden');

  const close = () => {
    root.classList.add('hidden');
    root.innerHTML = '';
    document.removeEventListener('keydown', onKey);
  };

  const onKey = (e) => {
    if (e.key === 'Escape') close();
  };
  document.addEventListener('keydown', onKey);

  root.addEventListener('click', (e) => {
    if (e.target === root) close();
  });
  root.querySelectorAll('[data-modal-close]').forEach((btn) => btn.addEventListener('click', close));

  const confirmBtn = root.querySelector('[data-modal-confirm]');
  if (confirmBtn) {
    confirmBtn.addEventListener('click', async () => {
      if (!onConfirm) { close(); return; }
      confirmBtn.disabled = true;
      try {
        const res = await onConfirm(root, close);
        if (res !== false) close();
      } catch (err) {
        showToast(err?.message || '操作失败', 'error');
      } finally {
        if (document.body.contains(confirmBtn)) confirmBtn.disabled = false;
      }
    });
  }

  if (onMount) onMount(root, close);
  return close;
}

/** Render simple line diff / conflict markers nicely. */
export function renderDiffLines(diffText, currentText = '', remoteText = '') {
  if (diffText && diffText.trim()) {
    return diffText.split('\n').map((line) => {
      let cls = '';
      if (line.startsWith('<<<<<<<') || line.startsWith('=======') || line.startsWith('>>>>>>>') || line.startsWith('@@')) {
        cls = 'hunk';
      } else if (line.startsWith('+')) {
        cls = 'add';
      } else if (line.startsWith('-')) {
        cls = 'del';
      }
      return `<div class="diff-line ${cls}">${esc(line || ' ')}</div>`;
    }).join('');
  }
  // Fallback line-by-line comparison if marked_diff wasn't provided
  const curLines = (currentText || '').split('\n');
  const remLines = (remoteText || '').split('\n');
  const curSet = new Set(curLines);
  const remSet = new Set(remLines);
  const out = [];
  out.push('<div class="diff-line hunk">@@ 当前版本 vs 冲突/远端版本 @@</div>');
  curLines.forEach((l) => {
    if (!remSet.has(l)) out.push(`<div class="diff-line del">- ${esc(l)}</div>`);
  });
  remLines.forEach((l) => {
    if (!curSet.has(l)) out.push(`<div class="diff-line add">+ ${esc(l)}</div>`);
  });
  if (out.length === 1) {
    out.push('<div class="diff-line">（两份文件内容无行级差异）</div>');
  }
  return out.join('');
}

/** Shorten auto session titles matching Router.app convention. */
export function shortAutoTitle(title) {
  if (!title) return '未命名会话';
  const m = String(title).match(/「([^」]{1,14})」子会话(?:（角色\s*([\w-]+)）)?/);
  if (!m) return title;
  return m[2] ? `${m[1]} · ${m[2]}` : m[1];
}

/** Safe localStorage JSON helpers */
export function lsGet(key, fallback) {
  try {
    const v = localStorage.getItem(key);
    return v ? JSON.parse(v) : fallback;
  } catch {
    return fallback;
  }
}

export function lsSet(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {}
}

/** Global delegated handler for copy-code buttons inside rendered markdown. */
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-copy-code]');
  if (!btn) return;
  const raw = decodeURIComponent(btn.getAttribute('data-copy-code') || '');
  const ok = await copyText(raw);
  if (ok) {
    const span = btn.querySelector('span');
    if (span) {
      const prev = span.textContent;
      span.textContent = '已复制';
      setTimeout(() => { span.textContent = prev; }, 1400);
    }
  }
});
