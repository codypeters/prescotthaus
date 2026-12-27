/* PrescottHaus: this worker does one thing, notifications for the page's owner. It caches nothing and answers no
   requests, so the page itself always comes fresh from the network. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
const HOME = new URL("./#requests", self.registration.scope).href;
self.addEventListener("push", (e) => {
  let n = {};
  try { n = (e.data.json() || {}).notification || {}; } catch (x) {}
  const badge = +n.app_badge;                 /* the number for the Home Screen icon; the page sets its own when it opens */
  if (badge > 0 && self.navigator && self.navigator.setAppBadge) self.navigator.setAppBadge(badge).catch(() => {});
  e.waitUntil(self.registration.showNotification(String(n.title || "Haus birds").slice(0, 60), {
    body: String(n.body || "There is something new on your bird page.").slice(0, 120),
    tag: "haus", icon: "icon-loon.png", badge: "icon-loon.png",
  }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    for (const c of await self.clients.matchAll({ type: "window", includeUncontrolled: true })) {
      if (c.url.startsWith(self.registration.scope)) { await c.focus(); c.postMessage({ open: "requests" }); return; }
    }
    await self.clients.openWindow(HOME);
  })());
});
