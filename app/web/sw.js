// AgentHub 推送用的 service worker。
// 推送本身不带内容：收到后回 AgentHub 取最新一条通知的标题和正文再显示。
const CACHE = "agenthub-v32";
self.addEventListener("install", (e) => { self.skipWaiting(); e.waitUntil(caches.open(CACHE).then((c) => c.addAll(["/", "/manifest.webmanifest", "/icon.png"]).catch(() => {}))); });

// 离线缓存：页面和聊天记录“先联网，连不上用缓存”；实时连接、上传、操作类请求不缓存。
function cacheable(url, req) {
  if (req.method !== "GET" || url.origin !== self.location.origin) return false;
  const p = url.pathname;
  if (p === "/api/stream" || p.startsWith("/preview/") || p.startsWith("/api/notify") || p.startsWith("/api/asr")) return false;
  if (p.startsWith("/api/")) return p === "/api/info" || p === "/api/tasks" || /^\/api\/tasks\/[^/]+$/.test(p) || p.startsWith("/api/image/") || p === "/api/quota";
  return true;
}
self.addEventListener("fetch", (event) => {
  const req = event.request, url = new URL(req.url);
  if (!cacheable(url, req)) return;
  const key = url.pathname.startsWith("/api/") ? url.pathname + (url.pathname.startsWith("/api/image/") ? url.search : "") : (req.mode === "navigate" ? "/" : url.pathname);
  event.respondWith((async () => {
    const c = await caches.open(CACHE);
    if (url.pathname.startsWith("/api/image/")) {
      const hit = await c.match(key);
      if (hit) return hit;
    }
    try {
      const r = await fetch(req);
      if (r.ok) c.put(key, r.clone()).catch(() => {});
      return r;
    } catch (e) {
      const hit = await c.match(key);
      if (!hit) throw e;
      const h = new Headers(hit.headers); h.set("X-AH-Cache", "1");
      return new Response(await hit.blob(), { status: hit.status, headers: h });
    }
  })());
});
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));

self.addEventListener("push", (event) => {
  event.waitUntil((async () => {
    let n = { title: "AgentHub", body: "有新消息", url: "/" };
    try {
      const r = await fetch("/api/notify/last", { credentials: "same-origin", cache: "no-store" });
      if (r.ok) n = Object.assign(n, await r.json());
    } catch (e) {}
    await self.registration.showNotification(n.title || "AgentHub", {
      body: n.body || "",
      icon: "/icon.png",
      badge: "/icon.png",
      tag: "agenthub-" + (n.url || ""),
      data: { url: n.url || "/" },
    });
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of all) {
      if ("focus" in c) {
        try { await c.navigate(url); } catch (e) {}
        return c.focus();
      }
    }
    return self.clients.openWindow(url);
  })());
});
