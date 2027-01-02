/* 量化回测 PWA Service Worker
 * 策略：
 *  - 页面导航与 /api/* 一律直连网络（数据必须最新，禁止缓存）
 *  - 静态资源（echarts.min.js、图标、manifest）cache-first + 后台更新（stale-while-revalidate）
 * 缓存版本升级时旧缓存自动清理。
 */
var CACHE_NAME = 'quant-pwa-v13';
var PRECACHE = [
  '/echarts.min.js',
  '/header.css',
  '/header.js',
  '/theme.css',
  '/theme.js',
  '/manifest.webmanifest',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/icon-maskable-512.png',
  '/icons/apple-touch-icon.png'
];

self.addEventListener('install', function (e) {
  e.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return cache.addAll(PRECACHE);
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (e) {
  e.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (k) {
        if (k !== CACHE_NAME) return caches.delete(k);
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;

  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 页面与接口：始终走网络，不缓存
  if (req.mode === 'navigate' || url.pathname.startsWith('/api/')) return;

  // /theme.js 内联服务端全局主题，须网络优先（离线时回退缓存）
  if (url.pathname === '/theme.js') {
    e.respondWith(
      fetch(req).then(function (resp) {
        if (resp && resp.ok) {
          var copy = resp.clone();
          caches.open(CACHE_NAME).then(function (cache) { cache.put(req, copy); });
        }
        return resp;
      }).catch(function () {
        return caches.open(CACHE_NAME).then(function (cache) { return cache.match(req); });
      })
    );
    return;
  }

  // 静态资源：先读缓存，后台静默更新
  if (url.pathname.startsWith('/icons/') ||
      url.pathname === '/echarts.min.js' ||
      url.pathname === '/header.css' ||
      url.pathname === '/header.js' ||
      url.pathname === '/theme.css' ||
      url.pathname === '/manifest.webmanifest') {
    e.respondWith(
      caches.open(CACHE_NAME).then(function (cache) {
        return cache.match(req).then(function (cached) {
          var fetchAndStore = fetch(req).then(function (resp) {
            if (resp && resp.ok) cache.put(req, resp.clone());
            return resp;
          }).catch(function () { return cached; });
          return cached || fetchAndStore;
        });
      })
    );
  }
});
