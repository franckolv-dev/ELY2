// Service worker d'Ely : démarrage instantané (coquille en cache) et notifications push.
const CACHE = "ely-v7";
const SHARED = "ely-share"; // reçu du menu Partager du téléphone, en attendant que la page le lise
const SHELL = ["/", "/static/style.css", "/static/js/app.js", "/static/js/api.js", "/static/js/chat.js",
  "/static/js/settings.js", "/static/js/util.js", "/static/js/voice.js", "/static/js/i18n.js", "/static/js/install.js", "/static/vendor/preact-htm.js",
  "/static/vendor/marked.js", "/static/vendor/purify.js", "/static/icons/icon.svg?v=2", "/static/icons/icon-192.png?v=2",
  "/static/fonts/dm-sans.woff2", "/static/fonts/newsreader.woff2"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE && k !== SHARED).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method === "POST" && url.origin === location.origin && url.pathname === "/share") {
    e.respondWith(receiveShare(e.request));
    return;
  }
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/files/") || url.pathname.startsWith("/ics/")) return;
  // réseau d'abord (toujours la dernière version), cache si hors ligne
  e.respondWith(
    fetch(e.request).then((res) => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
      return res;
    }).catch(() => caches.match(e.request).then((r) => r || caches.match("/")))
  );
});

async function receiveShare(request) {
  const form = await request.formData();
  const files = form.getAll("files").filter((f) => typeof f !== "string");
  await caches.delete(SHARED);
  const cache = await caches.open(SHARED);
  const text = ["title", "text", "url"].map((k) => form.get(k)).filter(Boolean).join("\n");
  await cache.put("/share/meta", new Response(JSON.stringify({ text, names: files.map((f) => f.name) })));
  await Promise.all(files.map((f, i) => cache.put(`/share/${i}`, new Response(f))));
  return Response.redirect("/share", 303);
}

self.addEventListener("push", (e) => {
  let data = {};
  try { data = e.data.json(); } catch { data = { title: "Ely", body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(data.title || "Ely", {
    body: data.body || "", tag: data.tag || undefined, renotify: !!data.tag, data: { url: data.url || "/" },
    icon: "/static/icons/icon-192.png?v=2", badge: "/static/icons/badge-96.png?v=2", vibrate: [80, 40, 80],
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const target = new URL(e.notification.data?.url || "/", location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    for (const c of list) {
      if (c.url.startsWith(location.origin)) { c.postMessage({ type: "open", url: target }); return c.focus(); }
    }
    return self.clients.openWindow(target);
  }));
});
