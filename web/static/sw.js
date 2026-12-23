// Service Worker para Palworld Server Manager (PWA) — versión automática desde ?v=<CHANGELOG.md>
const SW_VERSION = (() => {
  try {
    return new URL(self.location.href).searchParams.get('v') || '2.0.1';
  } catch (_) {
    return '2.0.1';
  }
})();
const CACHE_NAME = `pw-manager-cache-v${SW_VERSION}`;

const STATIC_ASSETS = [
  '/static/css/style.css',
  '/static/img/logo.svg',
  '/static/img/apple-touch-icon.png',
  '/static/img/icon-192.png',
  '/static/img/icon-512.png',
  '/static/manifest.json',
  '/static/js/i18n.js',
  '/static/js/i18n-ext/i18n-console.js',
  '/static/js/i18n-ext/i18n-players.js',
  '/static/js/i18n-ext/i18n-tasks.js',
  '/static/js/i18n-ext/i18n-webhooks.js',
  '/static/js/i18n-ext/i18n-backups.js',
  '/static/js/i18n-ext/i18n-files.js',
  '/static/js/i18n-ext/i18n-metrics.js',
  '/static/js/i18n-ext/i18n-app.js',
  '/static/js/i18n-ext/i18n-hub.js',
  '/static/js/app.js',
  '/static/js/hub.js',
  '/static/js/logs.js',
  '/static/js/console.js',
  '/static/js/metrics.js',
  '/static/js/players.js',
  '/static/js/tasks.js',
  '/static/js/backups.js',
  '/static/js/webhooks.js',
  '/static/js/settings.js',
  '/static/js/files.js',
  '/static/js/users.js',
  '/static/js/monitor.js',
  '/static/js/notifications.js'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(STATIC_ASSETS))
      .catch(() => {})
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

self.addEventListener('fetch', () => {
  return;
});
