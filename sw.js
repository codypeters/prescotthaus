/* PrescottHaus: this worker does one thing, notifications for the page's owner. It caches nothing and answers no
   requests, so the page itself always comes fresh from the network. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
const HOME = new URL("./#requests", self.registration.scope).href;
const HELPER = "61";                          /* which copy of this file a phone is running; a test notification prints it */
self.addEventListener("push", (e) => {
  let n = {}, top = {};
  try { top = e.data.json() || {}; n = top.notification || {}; } catch (x) {}
  e.waitUntil((async () => {
    /* the number for the Home Screen icon; the page sets its own when it is opened */
    const badge = +(n.app_badge || top.app_badge); let did = "no number";
    if (badge > 0) {
      if (!(self.navigator && self.navigator.setAppBadge)) did = "not offered here";
      else try { await self.navigator.setAppBadge(badge); did = "set to " + badge; } catch (x) { did = "refused: " + ((x && x.name) || "error"); }
    }
    /* the phone adds the app's name by itself, so the title is the message */
    const opt = { tag: "haus", icon: "icon-loon.png", badge: "icon-loon.png" };
    if (n.body) opt.body = String(n.body).slice(0, 120);
    if (top.k === "test") opt.body = "Helper " + HELPER + ". Icon badge " + did + ".";      /* only the watcher's own test says how it went */
    await self.registration.showNotification(String(n.title || "There is something new on your bird page.").slice(0, 80), opt);
  })());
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
