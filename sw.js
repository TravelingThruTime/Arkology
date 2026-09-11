// ── Arkology Service Worker ──────────────────────────────────────────────────
// Caches the background videos on first load. Every subsequent visit (and
// every loop of the video) is served instantly from local storage — zero
// network traffic, zero bandwidth cost for repeat users.

const CACHE   = 'ark-media-v1';
const VIDEOS  = ['/ark.mp4', '/ark2.mp4'];

// ── Install: pre-cache both videos in the background ────────────────────────
self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE).then(cache => {
      // fetch each video individually so one failure doesn't block the other
      return Promise.allSettled(
        VIDEOS.map(url =>
          fetch(url, { cache: 'no-store' })
            .then(resp => {
              if (resp.ok) return cache.put(url, resp);
            })
            .catch(() => {/* silently skip if video isn't present yet */})
        )
      );
    }).then(() => self.skipWaiting())
  );
});

// ── Activate: take control immediately, clean up old caches ─────────────────
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

// ── Fetch: serve videos from cache; pass everything else through ─────────────
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (!VIDEOS.includes(url.pathname)) return; // not a video — don't intercept

  event.respondWith(
    caches.open(CACHE).then(cache =>
      cache.match(url.pathname).then(cached => {
        if (cached) return cached.clone(); // serve from cache instantly

        // Not cached yet — fetch, store, and return
        return fetch(event.request).then(resp => {
          if (resp.ok) cache.put(url.pathname, resp.clone());
          return resp;
        });
      })
    )
  );
});
