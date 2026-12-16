// Network only. Never keep chat transcripts or replay queued requests offline.
self.addEventListener("fetch", event => {
  if (event.request.mode === "navigate") event.respondWith(fetch(event.request).catch(() =>
    new Response("ChatCode Remote is offline. Check Tailscale and the PC, then reload.", {headers: {"Content-Type":"text/plain"}})));
});

self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

// What each alert says when the hub sends no text of its own, as an older hub does.
const alerts = {
  test: "Alerts enabled for your shared sessions.",
  approval: "A tool needs your approval.",
  terminal: "An approval needs attention at the PC.",
  finished: "A final answer is ready.",
  attention: "A session needs your attention.",
  stalled: "The chat page stopped reporting while an answer was awaited.",
  ended: "A session has ended.",
};
// The session controls an alert may offer as buttons. Anything that runs tool calls stays in the app.
const controls = new Set(["retrieve", "resend", "reload_chat", "finish", "resume", "open_browser"]);
const sessionId = /^[a-f0-9]{32}$/;

self.addEventListener("push", event => {
  const {kind, session, title, body, actions} = event.data.json();
  if (!Object.hasOwn(alerts, kind)) return;
  const name = typeof title === "string" && title.slice(0, 60) || "ChatCode";
  const buttons = sessionId.test(session) && Array.isArray(actions) ? actions.filter(item => Array.isArray(item) &&
    controls.has(item[0]) && typeof item[1] === "string" && item[1]).slice(0, 2) : [];
  event.waitUntil(self.registration.showNotification(name, {
    body: typeof body === "string" && body.trim() ? Array.from(body).slice(0, 240).join("") : alerts[kind],
    icon: "/192.png", tag: kind + "-" + (session || "test"), renotify: true,
    data: {session, title: name, labels: Object.fromEntries(buttons)},
    actions: buttons.map(([action, label]) => ({action, title: label.slice(0, 40)})),
  }));
});

// A button on an alert asks the PC for that control at once. The hub checks that the session still offers it, and the
// answer replaces the alert.
async function control(id, action, label, title, tag) {
  let body;
  try {
    const response = await fetch("/session/" + id + "/control", {
      method: "POST", cache: "no-store", body: JSON.stringify({action}),
      headers: {"X-ChatCode-Remote": "1", "Content-Type": "application/json"},
    });
    const result = await response.json().catch(() => ({}));
    body = response.ok ? label + " requested. Tap to follow the session." : (result.error || "The PC did not take that request.");
  } catch {
    body = "Cannot reach the PC. Check Tailscale, then open ChatCode.";
  }
  await self.registration.showNotification(title || "ChatCode", {body, icon: "/192.png", tag, data: {session: id, title}});
}

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const {session: id, title, labels} = event.notification.data || {};
  const valid = sessionId.test(id);
  if (event.action && valid && labels && Object.hasOwn(labels, event.action) && controls.has(event.action)) {
    event.waitUntil(control(id, event.action, labels[event.action], title, event.notification.tag));
    return;
  }
  event.waitUntil(self.clients.openWindow(valid ? "/#session=" + id : "/"));
});
