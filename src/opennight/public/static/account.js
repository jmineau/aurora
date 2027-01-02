/* Aurora member page: sign in with a code from an email, then change your own alerts.
   The code is traded for a token, which this script keeps in localStorage and
   sends as Authorization: Bearer.
   /account#confirm=<token> is the link mailed to a new address, and
   /account#undo=<token> the one mailed to the old address afterwards: each
   shows a button, and only the button changes the address.  /account#stop=<token>
   is in every alert email, and its button turns the alerts to that address off.
   /account#alert=<key> is what a tap on an alert's notification opens (sw.js): three
   buttons, of which "Saw it" and "Looked, didn't see it" answer that alert.
   Everything is inserted with textContent (place names and notes are untrusted text). */
(function () {
  "use strict";
  // /static/account.html is this page without its headers: never run in a frame.
  if (window.top !== window.self) return;
  var KEY = "aurora-member-token";
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  // On a phone the line is below the map and "Report a night": the answer comes into view.
  function say(text) {
    $("message").textContent = text;
    if (text) $("message").scrollIntoView({ block: "nearest" });
  }
  function fail(e) { say(e.message); }

  var token = null;
  try { token = localStorage.getItem(KEY); } catch (e) {}
  function keep(t) {
    token = t;
    try { localStorage.setItem(KEY, t); } catch (e) {}
  }
  function show(signedIn) {
    codeStep(false);
    $("confirm").hidden = true;
    $("signin").hidden = signedIn;
    $("account").hidden = $("seen").hidden = !signedIn;
    if (!signedIn) $("admin-link").hidden = true;
  }
  function signOut() {
    // Another tab may have stored a newer token ("Sign out everywhere else"): leave that one.
    try { if (localStorage.getItem(KEY) === token) localStorage.removeItem(KEY); } catch (e) {}
    token = null;
    forget();
    show(false);
  }
  // The code field shows once a code was asked for, and goes whenever the page changes.
  function codeStep(on) {
    $("signin-form").hidden = !on;
    $("code").value = "";
  }

  function api(method, path, body) {
    var headers = { Accept: "application/json" };
    if (token) headers.Authorization = "Bearer " + token;
    var picture = body instanceof Blob;
    if (body && !picture) headers["Content-Type"] = "application/json";
    return fetch(path, { method: method, headers: headers, cache: "no-store", body: body && !picture ? JSON.stringify(body) : body })
      .then(function (r) {
        if (r.status === 401) {
          signOut();
          throw new Error("You are signed out. Sign in again with a code.");
        }
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (r.ok) {
            d.location = r.headers.get("Location");  // of the report just saved
            return d;
          }
          // The server's own sentence when it sent one (a validation error sends a list).
          var e = new Error(typeof d.detail === "string" ? d.detail
            : r.status === 422 ? "The server did not accept those values."
            : "That did not work (HTTP " + r.status + ").");
          e.status = r.status;
          e.noPlace = r.headers.get("X-Place") === "not-found";
          throw e;
        });
      });
  }

  // A slider and a box to type the same value in.  The box counts in `unit`s of
  // `per`.  `save` gets the value once a change is made (the slider let go, the box
  // left); a stored value between two steps stays until then, and is what shows.
  // Both start at `min`, or at 0.
  function slider(label, value, max, step, unit, per, save, min) {
    var row = el("div", "slide"), i = el("input"), box = el("input"), after = el("span"), moved = false;
    function said() {
      i.style.setProperty("--at", 100 * i.value / max + "%");  // where the track's color ends
      after.textContent = unit && (box.value === "0" ? "off" : unit);
      i.setAttribute("aria-valuetext", box.value + " " + after.textContent);
    }
    function show(v) { box.value = String(Math.round(v / per * 100) / 100); said(); }
    box.type = "number";
    box.min = String((min || 0) / per);
    box.max = String(max / per);
    box.step = "any";
    box.required = true;
    i.type = "range";
    i.min = String(min || 0);
    i.max = String(max);  // both before the value, which is cut to them
    i.step = String(step);
    i.value = String(value || 0);
    [i, box].forEach(function (n) { n.setAttribute("aria-label", label + (unit && ", in " + unit)); });
    show(value || 0);
    i.addEventListener("input", function () { moved = true; show(Number(i.value)); });
    box.addEventListener("input", function () { moved = true; i.value = String(box.value * per); said(); });
    [el("span", "", label), i, box, after].forEach(function (n) { row.appendChild(n); });
    row.addEventListener("change", function () {
      if (!moved || !box.reportValidity()) return;
      moved = false;
      save(per === 1 ? Number(box.value) : Math.round(box.value * per));
    });
    // What the server has; not over a change that is being made.
    row.set = function (v) { if (!moved) { i.value = String(v || 0); show(v || 0); } };
    return row;
  }

  // What a place is called on the page.
  function nameOf(s) { return s.nickname || s.address; }
  // Changes are saved as they are made, one after the other: an answer that overtook
  // a later one would show the place as it was.
  var saving = Promise.resolve(), waiting = 0;
  // A place is one line with its switch, and its settings open under it: one at a
  // time, by the shared name.
  function place(sub, host) {
    var box = el("div", "place"), item = box.appendChild(el("details"));
    var head = item.appendChild(el("summary")).appendChild(el("div")), inside = item.appendChild(el("div", "inside"));
    item.name = "place";
    item.id = "place-" + sub.id;  // for its ring on the map
    var title = head.appendChild(el("h3"));
    var line = head.appendChild(el("p", "fine"));
    function save(change) {
      say("");
      waiting++;
      saving = saving.then(function () { return api("PATCH", "/api/member/subscriptions/" + sub.id, change); })
        // The row that is on the page now: the list may have been drawn again meanwhile.
        .then(function (s) { places.forEach(function (p) { if (p.id === s.id) Object.assign(p, s); }); }, fail)
        // Shown once the last one is answered, or an early answer would pull back a
        // slider that is ahead of it.  After a refusal too: back to what the server has.
        .then(function () { if (!--waiting) channels(); });
      return saving;
    }
    // Beside the line, not in it: a switch inside a <summary> is lost to a screen reader.
    var active = box.appendChild(el("input", "switch"));
    active.type = "checkbox";
    active.setAttribute("role", "switch");
    active.addEventListener("change", function () { save({ active: active.checked }); });
    var address = inside.appendChild(el("p", "fine"));
    // At 0 a place alerts as often as the cooldown allows: only the host's sign-in may, for a drill.
    var threshold = inside.appendChild(slider("Alert at", sub.threshold, 100, 1, "", 1, function (v) { save({ threshold: v }); }, host ? 0 : 1));
    var pills = inside.appendChild(el("div", "pills"));
    pills.setAttribute("role", "group");
    function pill(name, press) {
      var b = pills.appendChild(el("button", "pill", name));
      b.type = "button";
      b.addEventListener("click", press);
      return b;
    }
    function toggle(key, other) {
      return function () {
        if (uses(sub)[key] && !uses(sub)[other]) { say("A place needs one channel. To stop its alerts, switch the place off."); return; }
        var change = {};
        change[key] = !uses(sub)[key];
        save(change);
      };
    }
    var email = pill("Email", toggle("email", "notify")), app = pill("App", toggle("notify", "email"));
    var add = pill("+ App", function () { openApp(sub); });
    add.classList.add("add");
    var more = inside.appendChild(el("details", "more")), what = more.appendChild(el("summary"));
    var nick = el("input");
    nick.type = "text";
    nick.maxLength = 40;
    nick.placeholder = "Home";
    nick.autocomplete = "off";
    nick.addEventListener("change", function () {
      var typed = nick.value;
      // Enter keeps the focus here, and a refused name must not stay as if it were saved.
      save({ nickname: typed }).then(function () { if (nick.value === typed) nick.value = sub.nickname || ""; });
    });
    var named = more.appendChild(el("label", "nick", "Nickname"));
    named.appendChild(nick);
    var drive = more.appendChild(slider("Drive up to", sub.max_drive_minutes, 240, 15, "hours", 60, function (v) { save({ max_drive_minutes: v }); }));
    var seen = more.appendChild(slider("Seen within", sub.sighting_km, 500, 50, "km", 1, function (v) { save({ sighting_km: Math.round(v) }); }));
    seen.title = "Also alert me when someone reports seeing the aurora this near";
    var remove = more.appendChild(el("button", "linklike", "Remove place"));
    remove.type = "button";
    remove.addEventListener("click", function () {
      // A second press would find the place gone and say so over the answer.
      remove.disabled = true;
      api("DELETE", "/api/member/subscriptions/" + sub.id).then(function (me) {
        render(me);
        say("Removed " + sub.address + ". Add it again the same way to bring it back with its settings.");
      }).catch(function (e) { remove.disabled = false; fail(e); });
    });
    function draw() {
      var on = uses(sub), by = [on.email && "email", on.notify && "app"].filter(Boolean).join(" and ");
      line.textContent = !sub.active ? "Off" : (sub.score === null ? "Alert at " : "Now " + Math.round(sub.score) + ", alert at ") +
        Math.round(sub.threshold * 100) / 100 + ", sent by " + by;
      var option = document.querySelector('#report-place option[value="s' + sub.id + '"]');
      title.textContent = nameOf(sub);
      if (option) option.textContent = nameOf(sub);
      address.textContent = sub.address;
      address.hidden = !sub.nickname;
      if (document.activeElement !== nick) nick.value = sub.nickname || "";
      active.setAttribute("aria-label", "Alerts for " + nameOf(sub));
      pills.setAttribute("aria-label", "Channels for " + nameOf(sub));
      active.checked = sub.active;
      threshold.set(sub.threshold);
      drive.set(sub.max_drive_minutes);
      seen.set(sub.sighting_km);
      email.setAttribute("aria-pressed", String(on.email));
      app.setAttribute("aria-pressed", String(on.notify));
      app.hidden = !live;
      add.hidden = !pushKey || live;
      pills.hidden = !pushKey;  // email is then the only channel there is
      var extra = [sub.max_drive_minutes && "drive up to " + Math.round(sub.max_drive_minutes / 60 * 100) / 100 + " h",
        sub.sighting_km && "seen within " + sub.sighting_km + " km"].filter(Boolean).join(", ");
      what.textContent = "More" + (extra && ": " + extra);
    }
    draws.push(draw);
    return box;
  }
  // Where the alerts of a place go, as the check cycle decides it: to my devices
  // when I have one, and by email when that is on or nothing else is.
  function uses(s) {
    var app = live && s.notify;
    return { notify: app, email: s.email || !app };
  }
  // The list of channels says which places use each.
  function used() {
    [["email", "email-used"], ["notify", "app-used"]].forEach(function (c) {
      var names = places.filter(function (s) { return s.active && uses(s)[c[0]]; }).map(nameOf);
      $(c[1]).textContent = names.length ? "Used for " + names.join("; ") + "." : "Not used for any place now.";
    });
  }

  // The map: a ring at each of my places, which opens its settings, and one dot per place
  // I reported from.  The rows are on their own page (observations.js), and a dot's
  // pop-up links to that place's rows there.
  var map = null, dots = null, rings = null, spots = [], places = [];
  // `box` makes the pop-up when it is opened, with the names of that moment.
  function spot(lat, lon, box, look, layer) { return L.circleMarker([lat, lon], look).bindPopup(box).addTo(layer); }
  // One spot is about 100 m; observations.js reads the same key.
  function keyOf(o) { return o.lat.toFixed(3) + "," + o.lon.toFixed(3); }
  // Nodes, not a string: Leaflet would insert a string as HTML.
  // `unnamed`: none of my places is there, so it can be made one.
  function about(p, name, unnamed) {
    var box = el("div");
    box.appendChild(el("b", "", name));
    box.appendChild(el("div", "", p.n + (p.n === 1 ? " report, " : " reports, ") + p.seen + " with aurora"));
    box.appendChild(el("div", "", "Last: " + local(p.latest, p.zone, { dateStyle: "medium" })));
    box.appendChild(el("a", "", p.n === 1 ? "See it" : "See them")).href = "/account/observations#" + p.key;
    if (unnamed) box.appendChild(naming(p));
    return box;
  }
  // A place with its alerts off: a spot to report from again, under a name of my own.
  function naming(p) {
    var form = el("form", "naming"), input = form.appendChild(el("input")), button = form.appendChild(el("button", "btn", "Save"));
    var problem = form.appendChild(el("p", "fine"));
    input.type = "text";
    input.required = true;
    input.maxLength = 40;
    input.placeholder = "Name this spot";
    input.setAttribute("aria-label", "Name this spot");
    button.type = "submit";
    problem.setAttribute("role", "alert");
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      button.disabled = true;
      var name = input.value.trim();
      api("POST", "/api/member/subscriptions", { place: p.name, spot: { lat: p.lat, lon: p.lon }, nickname: name, active: false }).then(function (me) {
        map.closePopup();
        render(me);
        say("Saved " + name + " to your places, with its alerts off. It is in the list when you report a night.");
      }).catch(function (e) {
        button.disabled = false;
        if (token) problem.textContent = e.message; else fail(e);
      });
    });
    return form;
  }
  function ring() {
    rings.clearLayers();
    places.forEach(function (s) {
      // The ring lies over the dot of reports made right here: that dot shows through
      // it, and its reports are in the ring's pop-up.
      var here = spots.find(function (p) { return p.key === keyOf(s); });
      spot(s.lat, s.lon, function () { return here ? about(here, nameOf(s)) : el("b", "", nameOf(s)); }, { radius: 9, weight: 4, fillOpacity: 0, className: "my-place" }, rings)
        .on("click", function () {
          var item = $("place-" + s.id);
          item.open = true;  // and the other one closes, by the shared name
          item.scrollIntoView({ block: "nearest" });
        });
    });
  }
  // What a dot's color can say, weakest to strongest of the five ramp steps.
  var COLORS = {
    // The strongest thing seen at the place, in the report form's order.
    saw: {
      steps: ["Nothing", "Camera only", "Faint", "Glow", "Rays"],
      step: function (p) { return p.best; }
    },
    // How long ago the latest report at the place was, in days.
    when: {
      steps: ["Older", "1 year", "90 days", "30 days", "7 days"],
      step: function (p) {
        var days = (Date.now() - p.latest) / 864e5;
        return days <= 7 ? 4 : days <= 30 ? 3 : days <= 90 ? 2 : days <= 365 ? 1 : 0;
      }
    }
  };
  // Local time at a place, as the report form takes it.  A browser may not know a new zone's name.
  function local(iso, zone, opts) {
    var d = new Date(iso);
    try { return d.toLocaleString([], Object.assign({ timeZone: zone || undefined }, opts)); }
    catch (e) { return d.toLocaleString([], Object.assign({ timeZone: "UTC" }, opts)) + " UTC"; }
  }
  // 0 nothing, 1 camera only, 2 faint (a Y reply has no strength), 3 glow, 4 rays.
  function strength(o) {
    if (!o.saw_aurora) return o.intensity === 1 ? 1 : 0;
    return (o.intensity || 1) + 1;
  }
  function paint() {
    if (!map) return;
    var by = COLORS[$("dot-color").value];
    var legend = $("dot-legend");
    legend.textContent = "";
    by.steps.forEach(function (label, i) {
      legend.appendChild(el("div", "", label)).prepend(el("i", "r" + (i + 1)));
    });
    dots.clearLayers();
    spots.forEach(function (p) {
      spot(p.lat, p.lon, function () {
        var mine = places.find(function (s) { return keyOf(s) === p.key; });
        return about(p, mine ? nameOf(mine) : p.name, !mine);
      }, { radius: 8, weight: 1, fillOpacity: 0.9, className: "obs-dot r" + (by.step(p) + 1) }, dots);
    });
    ring();  // over the dots, or one could take a ring's click
  }
  $("dot-color").addEventListener("change", paint);
  // The next person to sign in on this page must not see the last one's places.
  function forget() {
    spots = [];
    places = [];
    thisDevice = null;
    $("push-devices").textContent = "";
    $("app-channel").hidden = true;
    $("place-form").reset();
    adding(false);
    if (map) { dots.clearLayers(); rings.clearLayers(); map.closePopup(); }
    $("places-map").hidden = $("dot-key").hidden = true;
  }
  function plot() {
    // Leaflet loads after this script, so that a slow CDN cannot hold the page.
    if (!window.L && document.readyState !== "complete") {
      window.addEventListener("load", plot, { once: true });
      return;
    }
    var asked = token;
    if (!asked) return;
    api("GET", "/api/member/observations").then(function (list) {
      // Signed out, or someone else signed in, while the server answered.
      if (token !== asked) return;
      var byKey = {};
      spots = [];
      list.forEach(function (o) {
        if (o.lat === null) return;
        var key = keyOf(o);
        var p = byKey[key];
        if (!p) spots.push(p = byKey[key] = { key: key, lat: o.lat, lon: o.lon, name: o.place, zone: o.timezone, n: 0, seen: 0, best: 0, latest: 0 });
        p.n += 1;
        if (o.saw_aurora) p.seen += 1;
        p.best = Math.max(p.best, strength(o));
        p.latest = Math.max(p.latest, new Date(o.observed_at).getTime());
      });
      // Leaflet comes from a CDN: without it the rest of the page still works.
      $("places-map").hidden = !window.L;
      $("dot-key").hidden = !spots.length || !window.L;
      $("no-reports").hidden = !$("dot-key").hidden;
      $("no-reports").textContent = spots.length ? "The map did not load. \"Table\" has your reports." : "No reports yet.";
      if (!window.L) return;
      if (!map) {
        map = L.map("places-map", { worldCopyJump: true, minZoom: 2, zoomControl: false });
        L.control.zoom({ position: "topright" }).addTo(map);
        L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
          maxZoom: 19,  // the closest OpenStreetMap draws, to tell reports on one road apart
          // This page sends no referrer; OpenStreetMap's tile policy asks for one.
          referrerPolicy: "origin",
          attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
        }).addTo(map);
        dots = L.layerGroup().addTo(map);
        rings = L.layerGroup().addTo(map);  // last: the first drawing goes in this order
      }
      paint();
      // The box may have been hidden since the map last measured it (signed out).
      map.invalidateSize();
      var points = spots.concat(places).map(function (p) { return [p.lat, p.lon]; });
      if (!points.length) { map.setView([45, -100], 3); return; }
      // Beside the card with the places; on a phone that is below the map (style.css).
      var beside = window.matchMedia("(min-width: 801px) and (min-height: 501px)").matches;
      map.fitBounds(L.latLngBounds(points).pad(0.2), {
        maxZoom: 12, paddingTopLeft: beside ? [460, 80] : [0, 0],
        paddingBottomRight: beside ? [20, $("seen").offsetHeight + 50] : [0, 0]
      });
    }).catch(fail);
  }

  // The place list asks first ("Choose"), so nobody reports under the place
  // they drove away from: then my places, where an alert sent me, or anywhere.
  function choices(me) {
    var pick = $("report-place");
    pick.textContent = "";
    var ask = pick.appendChild(el("option", "", "Choose"));
    ask.value = "";
    ask.disabled = ask.defaultSelected = true;  // the default: what reset() goes back to
    function group(label, items) {
      if (!items.length) return;
      var g = pick.appendChild(document.createElement("optgroup"));
      g.label = label;
      items.forEach(function (i) { g.appendChild(el("option", "", i[1])).value = i[0]; });
    }
    group("My places", me.subscriptions.map(function (s) { return ["s" + s.id, nameOf(s)]; }));
    sites = me.alerted_sites.length;
    group("Where an alert sent me", me.alerted_sites.map(function (a) {
      var sent = local(a.sent_at, a.timezone, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
      return ["a" + a.id, a.place + " (alert " + sent + ")"];
    }));
    pick.appendChild(el("option", "", "Somewhere else")).value = "other";
  }

  // The typed place shows, and is needed, only for "Somewhere else".
  function elsewhere() {
    var on = $("report-place").value === "other";
    $("report-other").parentNode.hidden = !on;
    $("report-other").required = on;
  }
  $("report-place").addEventListener("change", function () { elsewhere(); here(""); });

  // "Use my location" fills in where the device is now: one of my places when it
  // is there, or its coordinates under "Somewhere else".  The list and the box
  // show what was filled in, since a night is often reported from another place.
  var sites = 0;  // how many alert sites the list has
  var asked = 0;  // an answer that comes after another choice, or a closed form, is dropped
  function here(text) { asked++; $("report-here-note").textContent = text; }
  function metres(a, b) {
    var degree = 111195;
    return Math.hypot((a.lat - b.lat) * degree, (a.lon - b.lon) * degree * Math.cos(a.lat * Math.PI / 180));
  }
  ["input", "place"].forEach(function (typed) { $("report-other").addEventListener(typed, function () { here(""); }); });
  // Browsers give a page on plain http no location.
  $("report-here").hidden = !navigator.geolocation || !window.isSecureContext;
  $("report-here").addEventListener("click", function () {
    here("Asking your device for its location…");
    var mine = asked;
    navigator.geolocation.getCurrentPosition(function (pos) {
      if (mine !== asked) return;
      var off = pos.coords.accuracy, far = off < 1000 ? Math.max(10, Math.round(off / 10) * 10) + " m" : Math.round(off / 1000) + " km";
      // A computer without GPS may know no more than its town: the sky glow and the
      // clouds there can be others.
      if (off > 5000) { here("Your device knows its location only to about " + far + ". Choose or type the place instead."); return; }
      // Three decimals, about 100 m: reports from one place are then mostly one spot on the map.
      var at = { lat: Number(pos.coords.latitude.toFixed(3)), lon: Number(pos.coords.longitude.toFixed(3)) };
      // What the server logged for a place holds this near to it as well.
      var near = places.filter(function (s) { return metres(at, s) <= Math.max(off, 500); })
        .sort(function (a, b) { return metres(at, a) - metres(at, b); });
      // Too rough to say: a point up to that far off would miss what was logged for the place.
      if (near.length && off > 500) {
        here("Your device knows its location only to about " + far + ". If you are at " + near.map(nameOf).join(" or ") + ", choose it in the list. Else type the place.");
        return;
      }
      $("report-place").value = near.length ? "s" + near[0].id : "other";
      elsewhere();
      if (!near.length) {
        $("report-other").value = at.lat + ", " + at.lon;
        $("report-other").picked = at;
      }
      here((near.length ? "You are at " + nameOf(near[0]) + "." : "Your location, to about " + far + "." + (sites ? " If an alert sent you here, choose that in the list." : "")) +
        " If you looked from somewhere else, change it.");
    }, function (e) {
      if (mine !== asked) return;
      here((e.code === 1 ? "Your location was not shared." : "Your device did not find its location.") + " Choose or type the place instead.");
    }, { enableHighAccuracy: true, timeout: 15000 });
  });

  // The box to add a place opens under "+ Add a place".
  function adding(on) {
    $("place-form").hidden = !on;
    $("place-add").setAttribute("aria-expanded", on);
  }

  function render(me) {
    show(true);
    $("who").textContent = $("email-address").textContent = me.address;
    $("admin-link").hidden = !me.is_admin;
    pushKey = me.push_key || null;  // these two before the places, which show the channels
    live = !!pushKey && me.has_device;
    var list = $("places");
    // A place that is open stays open.
    var open = places.filter(function (s) { return $("place-" + s.id).open; }).map(function (s) { return s.id; });
    list.textContent = "";
    draws = [];
    places = me.subscriptions;
    if (!places.length) list.appendChild(el("p", "empty", "You have no places yet. Add one to get alerts for it."));
    if (!places.length) adding(true);
    places.forEach(function (s) {
      list.appendChild(place(s, me.is_admin)).firstChild.open = places.length === 1 || open.indexOf(s.id) >= 0;
    });
    channels();
    paint();
    choices(me);
    elsewhere();
    $("report-photo-row").hidden = !me.photos;
  }

  // App: notifications on this phone or browser, which sw.js shows.  `pushKey` is the
  // server's public key; without one the server sends none and App is not offered.
  var pushKey = null;
  var live = false;       // whether one of my devices gets notifications
  var draws = [];         // one for each place: show it as it is now
  var thisDevice = null;  // this browser's row in the list, once the server has said which
  // Whether this browser can show notifications.  On an iPhone or iPad only the app on
  // the Home Screen can, not a tab (an iPad says it is a Mac, with a touch screen).
  function able() { return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window; }
  function apple() { return /iPhone|iPad/.test(navigator.userAgent) || navigator.maxTouchPoints > 1 && /Macintosh/.test(navigator.userAgent); }
  // Every place, and the list of channels, after a change of what there is.
  function channels() {
    draws.forEach(function (draw) { draw(); });
    used();
    if (!live) $("app-used").textContent = "Shows alerts on a phone or computer, also when OpenNight is closed.";
  }
  // The key as pushManager.subscribe takes it: bytes, from base64url.
  function bytes(b64) {
    var raw = atob(b64.replace(/-/g, "+").replace(/_/g, "/")), out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  // What this browser has from its push service, if notifications are on here.
  function subscribed() {
    return navigator.serviceWorker.getRegistration().then(function (reg) {
      return reg ? reg.pushManager.getSubscription() : null;
    });
  }
  function devices(d) {
    if (d.this) thisDevice = d.this;
    var here = d.devices.some(function (dev) { return dev.id === thisDevice && !dev.gone; });
    live = d.devices.some(function (dev) { return !dev.gone; });
    channels();
    $("app-channel").hidden = false;
    $("app-here").hidden = here;
    $("push-test").hidden = !live;
    $("app-status").textContent = live ? d.devices.filter(function (dev) { return !dev.gone; }).map(function (dev) { return dev.label || "A device"; }).join(", ")
      : d.devices.length ? "Stopped. Alerts come by email." : "Not set up";
    var list = $("push-devices");
    list.textContent = "";
    d.devices.forEach(function (dev) {
      var row = list.appendChild(el("li"));
      row.appendChild(el("span", "", (dev.label || "A device") + (dev.id === thisDevice ? " (this one)" : "") +
        (dev.gone ? ": stopped. Remove it, then add App again there." : "")));
      var remove = row.appendChild(el("button", "linklike", "Remove"));
      remove.type = "button";
      remove.addEventListener("click", function () {
        remove.disabled = true;
        // This browser's own: give the address back to its push service too.
        (dev.id === thisDevice ? subscribed().then(function (sub) { return sub && sub.unsubscribe(); }) : Promise.resolve())
          .then(function () { return api("DELETE", "/api/member/push/" + dev.id); })
          .then(function (left) {
            if (dev.id === thisDevice) thisDevice = null;
            devices(left);
            say("Removed " + (dev.label || "the device") + ". It gets no more notifications." + (live ? "" : " Your alerts come by email."));
          }).catch(function (e) { remove.disabled = false; fail(e); });
      });
    });
  }
  function notifications() {
    if (!pushKey) { $("app-channel").hidden = true; return; }
    var asked = token;
    // On in this browser: ask which device of the list it is.  Only asked, never
    // added: one that was removed elsewhere comes back with a tap on the button alone.
    (able() ? subscribed() : Promise.resolve(null)).then(function (sub) {
      return sub ? api("POST", "/api/member/push/this", { endpoint: sub.endpoint }) : api("GET", "/api/member/push");
    }).then(function (d) { if (token === asked) devices(d); }).catch(fail);
  }

  // The pop-up that adds App: for a place, from its "+ App", for all of them, from
  // "Account and channels", or for one more device.  With `help` it only tells how to
  // install the site as an app, on each kind of device.
  var addTo = null;      // the place it was opened from
  var installer = null;  // what Chrome and Edge offer a page that can be installed
  window.addEventListener("beforeinstallprompt", function (ev) {
    ev.preventDefault();  // the button asks instead
    installer = ev;
  });
  function steps(kind) {
    ["iphone", "android", "computer"].forEach(function (k) { $("steps-" + k).hidden = k !== kind; });
    $("app-kinds").querySelectorAll("button").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.kind === kind)); });
  }
  function openApp(sub, help) {
    var can = able(), ios = apple();
    addTo = sub;
    $("app-title").textContent = help ? "Add the app" : "App notifications";
    $("app-for").textContent = sub ? "For " + nameOf(sub) : live ? "For the places that use App" : "For all my places";
    $("app-for").hidden = help;
    $("app-note").hidden = help;
    $("app-note").textContent = can ? "Shows alerts on this device, also when OpenNight is closed."
      : ios ? "On an iPhone or iPad, alerts only work from the app on your Home Screen. Add it first:"
      : "This browser cannot show notifications. Try Chrome, Edge, Firefox or Safari, without a private window.";
    $("push-on").hidden = help || !can;
    $("app-install").hidden = help || !can || !installer;
    $("app-kinds").hidden = !help;
    $("app-steps").hidden = !help && (can || !ios);
    steps(ios ? "iphone" : /Android/.test(navigator.userAgent) ? "android" : "computer");
    $("app-problem").textContent = "";
    $("app-dialog").showModal();
  }
  $("app-here").addEventListener("click", function () { openApp(null, false); });
  $("app-help").addEventListener("click", function () { openApp(null, true); });
  $("app-kinds").addEventListener("click", function (ev) { if (ev.target.dataset.kind) steps(ev.target.dataset.kind); });
  $("app-dialog").addEventListener("click", closeOutside);
  $("install").addEventListener("click", function () {
    installer.prompt();
    installer = null;  // it asks once
    $("app-install").hidden = true;
  });
  $("push-on").addEventListener("click", function () {
    var button = $("push-on"), sub = addTo, others = sub && !live && places.length > 1;
    button.disabled = true;
    $("app-problem").textContent = "";
    // Asked straight from the tap: an iPhone lets a page ask at no other time.
    Promise.resolve(Notification.requestPermission()).then(function (answer) {
      if (answer !== "granted") throw new Error("Notifications are blocked for this site. Allow them in the browser's settings for it, then try again.");
      return navigator.serviceWorker.register("/static/sw.js", { scope: "/" });
    }).then(function () { return navigator.serviceWorker.ready; })
      .then(function (reg) { return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(pushKey) }); })
      .then(function (got) { return api("POST", "/api/member/push", Object.assign(got.toJSON(), { subscription_id: sub ? sub.id : undefined })); })
      .then(function (d) {
        // The first device also changed which places use App.
        return api("GET", "/api/member/me").then(function (me) {
          render(me);
          devices(d);
          $("app-dialog").close();
          say("App is on for this device" + (others ? ", for " + nameOf(sub) + " only. Your other places use email: open one to add App there too." : ". \"Send me a test\", under \"Account and channels\", \"App\", shows one."));
        });
      }).catch(function (e) {
        if (token && $("app-dialog").open) { $("app-problem").textContent = e.message; return; }
        $("app-dialog").close();  // signed out meanwhile (401), or closed already
        fail(e);
      }).then(function () { button.disabled = false; });
  });
  // "Send me a test", one in each channel.
  [["email-test", "/api/member/email/test"], ["push-test", "/api/member/push/test"]].forEach(function (t) {
    var button = $(t[0]);
    button.addEventListener("click", function () {
      button.disabled = true;
      say("Sending…");  // a mail server can take seconds
      api("POST", t[1]).then(function (d) { say(d.detail); })
        .catch(fail).then(function () { button.disabled = false; });
    });
  });

  $("code-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var button = ev.target.querySelector("button");
    button.disabled = true;
    api("POST", "/api/member/code", { email: $("email").value }).then(function (d) {
      say(d.detail);
      codeStep(true);
      $("code").focus();
    }).catch(function (e) {
      // No alerts go to that address: there is no code to type.
      if (e.status === 404) codeStep(false);
      fail(e);
    }).then(function () { button.disabled = false; });
  });
  $("signin-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var button = ev.target.querySelector("button");
    // A code works once: a second press would be refused, or wait behind the first.
    button.disabled = true;
    api("POST", "/api/member/signin", { email: $("email").value, code: $("code").value }).then(function (d) {
      keep(d.token);
      say("");
      return load();
    }).catch(fail).then(function () { button.disabled = false; });
  });
  $("place-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var name = $("place-name").value.trim(), button = ev.target.querySelector("button");
    // The lookup can take seconds: a second press would be refused as a duplicate.
    button.disabled = true;
    say("Looking up the place…");
    api("POST", "/api/member/subscriptions", { place: name, spot: $("place-name").picked }).then(function (me) {
      ev.target.reset();
      adding(false);
      $("place-add").focus();
      render(me);
      say("Added " + name + ". Its alerts are on. You can give it a nickname under \"More\".");
    }).catch(function (e) {
      if (!e.noPlace) { fail(e); return; }
      return $("place-name").offer(name, e.message).then(say);
    }).then(function () { button.disabled = false; });
  });
  $("place-add").addEventListener("click", function () {
    adding($("place-form").hidden);
    if (!$("place-form").hidden) $("place-name").focus();
  });
  $("place-name").addEventListener("place", function () { say("Press \"Add\" to get alerts there."); });
  $("pause").addEventListener("click", function () {
    api("POST", "/api/member/pause").then(function (me) {
      render(me);
      say("All alerts are off. Switch a place on to get its alerts again.");
    }).catch(fail);
  });
  $("new-link").addEventListener("click", function () {
    api("POST", "/api/member/token").then(function (d) {
      keep(d.token);
      say("Done. Other browsers are signed out; this one stays signed in.");
    }).catch(fail);
  });
  // A pop-up: the *open* button shows it, the *cancel* button or Esc closes it.
  function popup(dialog, open, cancel) {
    $(open).addEventListener("click", function () { $(dialog).showModal(); });
    $(cancel).addEventListener("click", function () { $(dialog).close(); });
  }
  $("share-about-open").addEventListener("click", function () { $("share-about").showModal(); });
  // The new address is asked for in a pop-up.  It closes on any answer, and
  // the answer shows in the message line, which stays in view (style.css).
  popup("email-dialog", "change-email", "email-cancel");
  $("email-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    $("email-dialog").close();
    api("POST", "/api/member/email", { email: $("new-email").value })
      .then(function (d) {
        $("new-email").value = "";
        say(d.detail);
      }).catch(fail);
  });
  // A night is reported in a pop-up too.  It stays open on a refusal, with
  // the reason in it, so the time or place can be corrected and sent again.
  popup("report-dialog", "report-open", "report-cancel");
  function problem(text) { $("report-problem").textContent = text; }
  // The file box is hidden in its button, so the button names the chosen file.
  function named() {
    var file = $("report-photo").files[0];
    $("report-photo-name").textContent = file ? "Photo: " + file.name : "Add a photo (optional)";
    $("report-share").hidden = !file;
  }
  $("report-photo").addEventListener("change", named);
  $("report-other").addEventListener("place", function () { problem(""); });
  // Each report starts from an empty form, after a save and after "Cancel".
  var forms = 0;  // how many were closed, so that an answer knows its form from a later one
  $("report-dialog").addEventListener("close", function () {
    forms++;
    problem("");
    $("report-form").reset();
    elsewhere();
    here("");
    named();
  });
  // While a report is sent the form stays: its answer closes it or shows in it.
  $("report-dialog").addEventListener("cancel", function (ev) {
    if ($("report-cancel").disabled) ev.preventDefault();
  });
  $("report-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    problem("");
    here("");
    var saw = $("report-saw").value;  // "y" or "n", then the strength
    var sky = $("report-clouds").value;
    // Sent as typed, without an offset: the server reads it as local time at the place.
    var when = $("report-when").value.trim();
    // A browser without a date and time picker shows a plain text field.
    if (!/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(when)) { problem("Enter the date and time like 2026-12-24T22:30."); return; }
    // Two posts at once could both be stored for one logged time.
    var send = ev.target.querySelector('button[type="submit"]'), cancel = $("report-cancel");
    send.disabled = cancel.disabled = true;
    problem("Sending…");  // the answer or the close replaces it
    // A second Esc closes a pop-up whatever "cancel" was told: the answer then
    // goes to the message line, and leaves a form opened since as it is.
    var form = forms;
    var place = $("report-place").value;  // "s" or "a" and an id, or "other"
    var id = Number(place.slice(1));
    var where = $("report-other").value.trim();
    var photo = $("report-photo").files[0], share = !$("report-share").hidden && $("report-public").checked;
    api("POST", "/api/member/observations", {
      // One of the three: a place of mine, an alert's site, or one I typed.
      subscription_id: place[0] === "s" ? id : undefined,
      alert_id: place[0] === "a" ? id : undefined,
      location: place === "other" ? where : undefined,
      spot: place === "other" ? $("report-other").picked : undefined,
      observed_at: when,
      saw_aurora: saw[0] === "y",
      intensity: Number(saw[1]),
      clouds: sky === "unsure" ? undefined : sky,
      note: $("report-note").value
    }).then(function (saved) {
      plot();
      if (form === forms) $("report-dialog").close();
      if (!photo) { say("Reported. Thank you."); return; }
      // The report is saved whatever happens to its photo, and the form is free again.
      say("Your report is saved. Sending the photo... Keep this page open.");
      shrinkPhoto(photo, 0.8).then(function (blob) {
        return api("PUT", saved.location + "/photo", blob);
      }).then(function () {
        if (!share) { say("Reported, with your photo. Only you can see it; \"Table\" has the box that shows it to everyone."); return; }
        // The tick is the agreement to the rules, as the line under the box says.
        return api("PUT", saved.location + "/photo/public", { agree: true }).then(function () {
          say("Reported, with your photo. Everyone can see it now; \"Table\" has the box that takes it back.");
        }, function (e) {
          say("Your report and its photo are saved, but only you can see the photo. \"Table\" has the box that shows it to everyone. The reason: " + e.message);
        });
      }, function (e) {
        say("Your report is saved, but the photo is not. You can add it to the report under \"Table\". The reason: " + e.message);
      });
    }).catch(function (e) {
      if (e.noPlace && form === forms) {
        var still = function () { return form === forms; };
        return $("report-other").offer(where, e.message, still).then(function (text) { (still() ? problem : say)(text); });
      }
      if (token && form === forms) { problem(e.message); return; }
      // Signed out meanwhile (401): the page is the sign-in form now.
      if (!token) $("report-dialog").close();
      fail(e);
    }).then(function () { send.disabled = cancel.disabled = false; });
  });
  $("sign-out").addEventListener("click", function () {
    // This browser's notifications end with its sign-in, or the next person at it
    // would be shown this member's alerts.  First at the browser, which needs no
    // connection; a device the server could not be told of ends at the next alert.
    var device = thisDevice;
    (device ? subscribed().then(function (sub) { return sub && sub.unsubscribe(); })
      .then(function () { return api("DELETE", "/api/member/push/" + device); }) : Promise.resolve())
      .catch(function () {})
      .then(function () {
        signOut();
        say("Signed out on this browser." + (device ? " It gets no more notifications." : ""));
      });
  });

  // Show the member's page with the remembered token, or the sign-in form without one.
  function load() {
    if (!token) { show(false); return; }
    return api("GET", "/api/member/me").then(function (me) {
      render(me);
      plot();
      notifications();
    }).catch(function (e) {
      // Not a 401 (the server or the network failed): keep the token for a reload.
      say(token ? "Could not load your alerts. Reload the page to try again." : e.message);
    });
  }

  // The links in our mails.  Opening one only shows the button.
  var LINKS = {
    "confirm=": {
      path: "/api/member/email/confirm",
      button: "Send my alerts here",
      title: "Confirm your new address",
      text: "Press the button to have your aurora alerts sent to the address this link was mailed to. Nothing changes until you do.",
      done: "Done. Your alerts now go to this address, and so do sign-in codes. Other browsers are signed out."
    },
    "undo=": {
      path: "/api/member/email/undo",
      button: "Send my alerts here",
      title: "Undo the change of address",
      text: "Press the button to have your aurora alerts sent to this address again. Sign-in codes then come here too. Nothing changes until you do.",
      done: "Done. Your alerts come to this address again, and so do sign-in codes. Other browsers are signed out."
    },
    "stop=": {
      inPath: true,  // its token, as mail programs send it
      path: "/api/member/unsubscribe/",
      button: "Stop these emails",
      title: "Stop these emails",
      text: "Press the button to turn off all aurora alerts to the address this link was mailed to. Nothing changes until you do.",
      done: "Done. Alerts to that address are off. If another one comes, use the link in that one. To turn them on again, sign in and switch a place on."
    },
    // A tap on an alert's notification.  The key answers that alert, without a sign-in.
    "alert=": {
      path: "/api/member/push/answer",
      button: "Saw it",
      title: "Did you see the aurora?",
      text: "This is about the alert you were just sent. A \"no\" from someone who looked helps as much as a \"yes\": both teach the alerts when the sky really shows it.",
      done: "Thank you. Your answer is saved if the alert came in the last 24 hours. For an older night, use \"Report a night\"."
    }
  };
  var link = null;       // the LINKS entry for the link that was opened
  var linkToken = null;
  var yes = $("confirm-yes"), no = $("confirm-no"), skip = $("confirm-skip");
  // `saw` is the answer to an alert, sent with its key; the other links send nothing
  // but their token.  Both go in the body, which no log keeps.
  function press(saw) {
    var done = link.done;
    yes.disabled = no.disabled = skip.disabled = true;
    (link.inPath ? api("POST", link.path + encodeURIComponent(linkToken))
      : api("POST", link.path, link === LINKS["alert="] ? { key: linkToken, saw_aurora: saw } : { token: linkToken })).then(function (d) {
      // The answer to the other two is this member's new sign-in token: every older one has stopped.
      if (d.token) keep(d.token);
      history.replaceState(null, "", location.pathname);
      load();
      say(done);
    }).catch(function (e) {
      // The server said no, so the link is of no more use: back to the page.
      // A network failure (no status), a server error or "too many" keeps it for another try.
      if (e.status < 500 && e.status !== 429) {
        history.replaceState(null, "", location.pathname);
        load();
      }
      say(e.message);
    }).then(function () { yes.disabled = no.disabled = skip.disabled = false; });
  }
  yes.addEventListener("click", function () { press(true); });
  no.addEventListener("click", function () { press(false); });
  // Not a "no": someone who did not look says nothing about the sky, so nothing is sent.
  skip.addEventListener("click", function () {
    history.replaceState(null, "", location.pathname);
    load();
    say("OK. Nothing was logged.");
  });

  function start() {
    var hash = location.hash.slice(1);
    var prefix = Object.keys(LINKS).filter(function (p) { return hash.indexOf(p) === 0; })[0];
    if (!prefix) {
      // Anything else after # is a sign-in link from before the codes: it opens nothing now.
      if (hash) {
        history.replaceState(null, "", location.pathname);
        if (!token) say("Sign-in links no longer work. Enter your address to get a code.");
      }
      load();
      return;
    }
    link = LINKS[prefix];
    linkToken = hash.slice(prefix.length);
    show(false);
    say("");
    $("signin").hidden = true;
    $("confirm-title").textContent = link.title;
    $("confirm-text").textContent = link.text;
    yes.textContent = link.button;
    no.hidden = skip.hidden = link !== LINKS["alert="];
    $("confirm").hidden = false;
  }
  // A link pasted into a tab that already shows this page only changes the hash.
  window.addEventListener("hashchange", function () { if (location.hash.length > 1) start(); });
  start();
})();
