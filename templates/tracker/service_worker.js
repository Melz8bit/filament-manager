// Filament Tracker service worker. Network first for everything; the only thing
// cached is the offline notice, shown when a page can't be reached at all.
const CACHE = "filament-offline-v1";
const OFFLINE_URL = "{{ offline_url }}";

self.addEventListener("install", (event) => {
    event.waitUntil(caches.open(CACHE).then((cache) => cache.add(new Request(OFFLINE_URL, {cache: "reload"}))));
    self.skipWaiting();
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
            .then(() => self.clients.claim())
    );
});

self.addEventListener("fetch", (event) => {
    if (event.request.mode !== "navigate") return;  // HTMX, static files, forms: untouched
    event.respondWith(
        fetch(event.request).catch(() => caches.match(OFFLINE_URL))
    );
});
