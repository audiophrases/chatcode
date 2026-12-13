// Network only. Never keep chat transcripts or replay queued requests offline.
self.addEventListener("fetch", event => {
  if (event.request.mode === "navigate") event.respondWith(fetch(event.request).catch(() =>
    new Response("ChatCode Remote is offline. Check Tailscale and the PC, then reload.", {headers: {"Content-Type":"text/plain"}})));
});
