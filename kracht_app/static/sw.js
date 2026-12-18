// Service worker: de app-schil (HTML/CSS/JS/iconen) ook zonder verbinding,
// zodat de pagina in de sportschool altijd opent. Netwerk eerst (thuis is
// dat snel en zo zie je een update meteen), cache als terugval. De API gaat
// nooit via de cache: een set moet echt bij de server aankomen (de pagina heeft
// daar zelf een wachtrij voor).
const CACHE = "kracht-v4";
const SHELL = ["/", "/static/app.css?v=4", "/static/app.js?v=4", "/static/manifest.webmanifest",
  "/static/icon-192.png", "/static/apple-touch-icon.png"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) return;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok) { const kopie = r.clone(); caches.open(CACHE).then(c => c.put(e.request, kopie)); }
    return r;
  }).catch(() => caches.match(e.request).then(r => r || caches.match("/"))));
});
