/* Aurora member page: sign in with the link from an email, then change your own alerts.
   The link is /manage#<token>.  The part after # is never sent to a server; this
   script keeps it in localStorage and sends it as Authorization: Bearer.
   Everything is inserted with textContent (place names are untrusted text). */
(function () {
  "use strict";
  var KEY = "aurora-member-token";
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function say(text) { $("message").textContent = text; }
  function fail(e) { say(e.message); }

  var token = null;
  try { token = localStorage.getItem(KEY); } catch (e) {}
  function keep(t) {
    token = t;
    try { localStorage.setItem(KEY, t); } catch (e) {}
  }
  // A link that was just opened wins over a remembered token.  Take it out of
  // the address bar, so it is not left in the history or copied with the URL.
  if (location.hash.length > 1) {
    keep(location.hash.slice(1));
    history.replaceState(null, "", location.pathname);
  }

  function show(signedIn) {
    $("signin").hidden = signedIn;
    $("account").hidden = !signedIn;
  }
  function signOut() {
    token = null;
    try { localStorage.removeItem(KEY); } catch (e) {}
    show(false);
  }

  function api(method, path, body) {
    var headers = { Accept: "application/json" };
    if (token) headers.Authorization = "Bearer " + token;
    if (body) headers["Content-Type"] = "application/json";
    return fetch(path, { method: method, headers: headers, cache: "no-store", body: body ? JSON.stringify(body) : undefined })
      .then(function (r) {
        if (r.status === 401) {
          signOut();
          throw new Error("That link no longer works. Ask for a new one.");
        }
        if (r.status === 422) throw new Error("The server did not accept those values.");
        if (!r.ok) throw new Error("That did not work (HTTP " + r.status + ").");
        return r.json();
      });
  }

  function field(label, input) {
    var l = el("label", "", label);
    l.appendChild(input);
    return l;
  }
  function number(value, max, step) {
    var i = el("input");
    i.type = "number";
    i.min = "0";
    i.max = String(max);
    i.step = step;
    i.required = true;
    i.value = String(value || 0);
    return i;
  }

  function place(sub) {
    var form = el("form", "card place");
    form.appendChild(el("h3", "", sub.address));
    var threshold = number(sub.threshold, 100, "any");
    var drive = number(sub.max_drive_minutes, 240, "1");
    var active = el("input");
    active.type = "checkbox";
    active.checked = sub.active;
    form.appendChild(field("Alert me when the score is at least (0 to 100)", threshold));
    form.appendChild(field("Also look within this many minutes of driving (0 is off, up to 240)", drive));
    form.appendChild(field("Alerts on ", active));
    var save = el("button", "btn", "Save");
    save.type = "submit";
    form.appendChild(save);
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      api("PATCH", "/api/member/subscriptions/" + sub.id, {
        threshold: Number(threshold.value),
        max_drive_minutes: Number(drive.value),
        active: active.checked
      }).then(function () { say("Saved " + sub.address + "."); }).catch(fail);
    });
    return form;
  }

  function render(me) {
    show(true);
    $("who").textContent = me.address;
    var list = $("places");
    list.textContent = "";
    if (!me.subscriptions.length) list.appendChild(el("p", "empty", "You have no places yet."));
    me.subscriptions.forEach(function (s) { list.appendChild(place(s)); });
  }

  $("link-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    api("POST", "/api/member/link", { email: $("email").value })
      .then(function (d) { say(d.detail); }).catch(fail);
  });
  $("pause").addEventListener("click", function () {
    api("POST", "/api/member/pause").then(function (me) {
      render(me);
      say("All alerts are off. To turn a place back on, tick \"Alerts on\" and save it.");
    }).catch(fail);
  });
  $("new-link").addEventListener("click", function () {
    api("POST", "/api/member/token").then(function (d) {
      keep(d.token);
      say("Done. Older links and other browsers are signed out; this one stays signed in.");
    }).catch(fail);
  });
  $("sign-out").addEventListener("click", function () {
    signOut();
    say("Signed out on this browser.");
  });

  if (token) api("GET", "/api/member/me").then(render).catch(fail);
  else show(false);
})();
