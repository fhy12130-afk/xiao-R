/* 小r 集群工作台 Service Worker — 网络优先静态缓存 + API/SSE/反代直通网络 */
const CACHE_NAME = 'xiaor-workbench-v4';

const SHELL_ASSETS = [
  '/',
  '/index.html',
  '/manifest.webmanifest',
  '/css/tokens.css',
  '/css/layout.css',
  '/css/components.css',
  '/vendor/marked.min.js',
  '/icons/avatar-64.png?v=20261209',
  '/icons/favicon-32.png?v=20261209',
  '/icons/icon-192.png?v=20261209',
  '/icons/apple-touch-icon.png?v=20261209',
  '/js/app.js',
  '/js/api.js',
  '/js/state.js',
  '/js/utils.js',
  '/js/icons.js',
  '/js/tabs/overview.js',
  '/js/tabs/chat.js',
  '/js/tabs/mail.js',
  '/js/tabs/memory.js',
  '/js/tabs/skills.js',
  '/js/tabs/patrol.js',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // API、SSE 流、WebSocket 与同域反代 /mail、/mcp 严禁缓存，始终直连网络
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/mail') ||
    url.pathname.startsWith('/mcp') ||
    url.pathname.startsWith('/ws') ||
    request.headers.get('accept')?.includes('text/event-stream')
  ) {
    return;
  }

  // 静态壳资源：Network-First（在线时立即拿到最新更新，断网时无缝回退缓存）
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response && response.status === 200 && response.type === 'basic') {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(request))
  );
});
