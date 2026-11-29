// Offline shell: the query page, the calculators and the last series/site lists keep working without a connection.
// Answers (/api/diagnose, /api/plan) need the server; the pages say so when it cannot be reached.
const CACHE = "fa-shell-v2";
const SHELL = ["/", "/tools.html", "/calc.js", "/manifest.json", "/icon-192.png"];
const OFFLINE_OK = ["/api/series", "/api/site", "/api/health", "/api/drive-research"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  const p = url.pathname;
  if (p.startsWith("/admin") || p.startsWith("/api/admin")) return; // never cache the admin side
  const cacheable = SHELL.includes(p) || OFFLINE_OK.includes(p) || p === "/icon-512.png" || p.startsWith("/api/flows") || p === "/api/drawings/search" || /^\/api\/drawings\/[^/]+\/preview$/.test(p);  // flows and viewed drawings work offline
  if (!cacheable) return;
  // network first (so updates show up at once), the cached copy when offline
  e.respondWith(
    fetch(req).then((res) => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(req, copy)); }
      return res;
    }).catch(() => caches.match(req).then((hit) => hit || new Response("", { status: 503 })))
  );
});
