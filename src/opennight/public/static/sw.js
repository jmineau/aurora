/* OpenNight's service worker: it shows the notifications the server pushes to this
   phone or browser (channels/push.py) and takes the answer to one.  It handles no
   page request, so every page loads as it does without it.

   A push is JSON: { title, body, key }.  `key` is the one-time key of an alert: with
   it this worker tells the server the notification was shown (the push service only
   says it took the message) and sends the answer of its two buttons, neither of which
   needs the member's sign-in, which a worker cannot read.  The key goes in the body
   of a request, never in its address: a server's log keeps addresses.  A push without
   a key (the member's own test) is shown with nothing to answer. */
"use strict";

var ICON = "/static/icon_192.png";
// Where the phone shows buttons (Android).  "Didn't look" is the third answer on the
// page that a tap opens; not answering means the same.
var ANSWERS = [
  { action: "yes", title: "Saw it" },
  { action: "no", title: "Looked, didn't see it" }
];
var THANKS_MS = 4000;  // how long the thanks for an answer stays
function post(path, body) {
  return fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

self.addEventListener("push", function (ev) {
  var d = {};
  try { d = ev.data.json() || {}; } catch (e) {}
  var options = { body: d.body || "", icon: ICON, data: { key: d.key || null } };
  if (d.key) {
    options.tag = d.key;
    options.actions = ANSWERS;
  }
  // Every push is shown, whatever it holds: an iPhone ends the notifications of a
  // site that stays silent.
  ev.waitUntil(self.registration.showNotification(d.title || "OpenNight", options).then(function () {
    if (!d.key) return;
    return post("/api/member/push/shown", { key: d.key })
      .catch(function () {});  // the alert was shown all the same
  }));
});

self.addEventListener("notificationclick", function (ev) {
  var key = ev.notification.data && ev.notification.data.key;
  ev.notification.close();
  if (!key || (ev.action !== "yes" && ev.action !== "no")) {
    // A tap on the notification itself: the page with the three answers.
    ev.waitUntil(self.clients.openWindow(key ? "/account#alert=" + encodeURIComponent(key) : "/account"));
    return;
  }
  // One of the two buttons: the answer goes without opening the page.
  ev.waitUntil(post("/api/member/push/answer", { key: key, saw_aurora: ev.action === "yes" })
    .then(function (r) { return r.ok; }, function () { return false; }).then(function (sent) {
    // Said either way: without it a press looks like nothing happened.  The server
    // answers the same for an alert too old to count, so this claims no more than
    // the page does.  One that did not get through keeps the key, so a tap opens
    // the page to answer there.
    return self.registration.showNotification("OpenNight", {
      body: sent ? "Thank you. Your answer counts if the alert came in the last 24 hours." : "Your answer did not get through. Tap to answer on the page.",
      icon: ICON,
      tag: key,
      data: { key: sent ? null : key }
    }).then(function () {
      // The thanks asks for nothing, so it goes by itself: a phone keeps a
      // notification, and the dot on the app's icon, until it is tapped or swiped away.
      if (!sent) return;
      return new Promise(function (done) { setTimeout(done, THANKS_MS); })
        .then(function () { return self.registration.getNotifications({ tag: key }); })
        .then(function (all) { all.forEach(function (n) { n.close(); }); });
    });
  }));
});
