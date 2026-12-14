// Network only. Never keep chat transcripts or replay queued requests offline.
self.addEventListener("fetch", event => {
  if (event.request.mode === "navigate") event.respondWith(fetch(event.request).catch(() =>
    new Response("ChatCode Remote is offline. Check Tailscale and the PC, then reload.", {headers: {"Content-Type":"text/plain"}})));
});

self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

const alerts = {
  test: "Alerts enabled for your shared sessions.",
  approval: "A tool needs your approval.",
  terminal: "An approval needs attention at the PC.",
  finished: "A final answer is ready.",
  attention: "A session needs your attention.",
};
self.addEventListener("push", event => {
  const {kind, session, title} = event.data.json();
  if (!Object.hasOwn(alerts, kind)) return;
  event.waitUntil(self.registration.showNotification(typeof title === "string" && title.slice(0, 40) || "ChatCode", {
    body: alerts[kind], icon: "/192.png", tag: kind + "-" + (session || "test"),
    data: {session}, renotify: true,
  }));
});
self.addEventListener("notificationclick", event => {
  event.notification.close();
  const id = event.notification.data?.session;
  event.waitUntil(self.clients.openWindow(/^[a-f0-9]{32}$/.test(id) ? "/#session=" + id : "/"));
});
