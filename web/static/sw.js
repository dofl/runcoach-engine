// RunCoach Service Worker: Offline-first PWA Cache + Web Push (Android/Chrome/Firefox + iOS 16.4+ PWA)
const CACHE_NAME = 'runcoach-pwa-v4';
const STATIC_ASSETS = [
  '/static/app.css',
  '/static/app.js',
  '/static/leaflet.css',
  '/static/leaflet.js',
  '/static/manifest.json',
  '/static/apple-touch-icon.jpg',
  '/static/icon-192.png',
  '/static/badge-96.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(STATIC_ASSETS).catch(() => {}))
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
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 1. Static assets: network-first for JS/CSS (prevents stale UI on iOS PWA updates), cache fallback offline
  if (url.pathname.startsWith('/static/')) {
    const isCode = url.pathname.endsWith('.js') || url.pathname.endsWith('.css');
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        if (isCode) {
          try {
            const resp = await fetch(req);
            if (resp && resp.ok) cache.put(req, resp.clone());
            return resp;
          } catch (e) {
            const cached = await cache.match(req);
            return cached || new Response('Offline', { status: 503 });
          }
        }
        const cached = await cache.match(req);
        const netPromise = fetch(req).then((resp) => {
          if (resp && resp.ok) cache.put(req, resp.clone());
          return resp;
        }).catch(() => null);
        return cached || (await netPromise) || new Response('Offline', { status: 503 });
      })
    );
    return;
  }

  // 2. Plan JSON API: network-first with offline fallback (next workout always readable offline)
  if (url.pathname.startsWith('/api/athletes/') && url.pathname.endsWith('/plan')) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        try {
          const resp = await fetch(req);
          if (resp && resp.ok) cache.put(req, resp.clone());
          return resp;
        } catch (e) {
          const cached = await cache.match(req);
          return cached || new Response(JSON.stringify({ offline: true, error: 'offline' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          });
        }
      })
    );
    return;
  }

  // 3. Dashboard navigation: network-first, fallback to last cached dashboard when offline
  if (req.mode === 'navigate' && (url.pathname === '/' || url.pathname === '')) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        try {
          const resp = await fetch(req);
          if (resp && resp.ok && resp.type === 'basic') {
            cache.put('/', resp.clone());
          }
          return resp;
        } catch (e) {
          const cached = await cache.match('/');
          return cached || new Response(
            '<!doctype html><html lang="nl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark">' +
            '<body style="font-family:system-ui;padding:32px;text-align:center"><h2>RunCoach Offline</h2>' +
            '<p>Geen internetverbinding. Probeer het opnieuw zodra je bereik hebt.</p></body></html>',
            { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
          );
        }
      })
    );
  }
});

self.addEventListener('push', (event) => {
  event.waitUntil((async () => {
    let title = 'RunCoach';
    let body = 'Je hebt een nieuwe melding in RunCoach.';
    let url = '/?tab=notifications';
    try {
      const resp = await fetch('/api/notifications/latest', { credentials: 'include', cache: 'no-store' });
      if (resp.ok) {
        const data = await resp.json();
        if (data && data.title) title = data.title;
        if (data && data.body) body = data.body;
        if (data && data.url) url = data.url;
      }
    } catch (e) {
      // Fallback to default notification text
    }
    await self.registration.showNotification(title, {
      body,
      icon: '/static/icon-192.png',
      // Android status bar renders only the badge's alpha channel -> monochrome PNG
      badge: '/static/badge-96.png',
      tag: 'runcoach',
      renotify: true,
      vibrate: [120, 60, 120],
      timestamp: Date.now(),
      data: { url },
    });
  })());
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/?tab=notifications';
  event.waitUntil((async () => {
    const allClients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of allClients) {
      if (new URL(client.url).origin !== self.location.origin || !('focus' in client)) continue;
      try {
        // navigate() rejects for clients this worker doesn't control (common on Android) -> fall through
        const nav = 'navigate' in client ? await client.navigate(targetUrl) : null;
        return (nav || client).focus();
      } catch (e) {
        break;
      }
    }
    if (self.clients.openWindow) {
      return self.clients.openWindow(targetUrl);
    }
  })());
});
