/* Aurora member page: all of my observations as a table.  The map of them
   is on /account (account.js); a place's pop-up there links here as
   /account/observations#<lat>,<lon> for that place's rows only.
   Signed in by the token that /account keeps in localStorage; without one,
   or with one that no longer works, this page sends you there.
   Everything is inserted with textContent or as DOM nodes, never as HTML
   (place names and notes are untrusted text). */
(function () {
  "use strict";
  // /static/observations.html is this page without its headers: never run in a frame.
  if (window.top !== window.self) return;
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  var token = null;
  try { token = localStorage.getItem("aurora-member-token"); } catch (e) {}
  if (!token) { location.replace("/account"); return; }

  // The report form's words for it (account.html); a Y or N reply has no strength.
  var SAW = {
    n0: "Saw nothing",
    n1: "Only the camera saw it",
    y1: "Faint, by eye",
    y2: "Plain glow, easy to see",
    y3: "Rays, pillars or movement"
  };
  function saw(o) {
    return SAW[(o.saw_aurora ? "y" : "n") + o.intensity] || (o.saw_aurora ? "Saw it" : "Saw nothing");
  }
  var CLOUDS = { clear: "Clear", partly: "Partly cloudy", cloudy: "Cloudy" };
  // Local time at a place, as the report form takes it.  A browser may not know a new zone's name.
  function local(iso, zone, opts) {
    var d = new Date(iso);
    try { return d.toLocaleString([], Object.assign({ timeZone: zone || undefined }, opts)); }
    catch (e) { return d.toLocaleString([], Object.assign({ timeZone: "UTC" }, opts)) + " UTC"; }
  }
  function when(o) {
    return local(o.observed_at, o.timezone, { dateStyle: "medium", timeStyle: "short" });
  }
  function percent(x) { return Math.round(x) + "%"; }
  // A percent chance with a calibration loaded, else points out of 100: the
  // log does not say which, so it is shown as a bare number.
  function score(x) { return String(Math.round(x)); }

  var all = []; // every observation, newest first

  // One observation in full: what was reported, and the sky the server has for it.
  function detail(o) {
    facts(o);
    photo(o);
    editing(false);
    $("detail").showModal();
  }
  function facts(o) {
    $("detail-title").textContent = when(o);
    var list = $("detail-list");
    list.textContent = "";
    function line(label, text) {
      list.appendChild(el("dt", "", label));
      list.appendChild(el("dd", "", text));
    }
    if (o.nickname) line("Place", o.nickname);
    line("Where", o.place);
    if (o.lat !== null) line("Coordinates", o.lat.toFixed(2) + ", " + o.lon.toFixed(2));
    line("What you saw", saw(o));
    if (o.clouds) line("The sky you saw", CLOUDS[o.clouds]);
    if (o.note) line("Note", o.note);
    var sky = o.sky;
    if (!sky) {
      line("The sky then", "Waiting for the weather archive");
    } else {
      if (sky.score !== null) line("Score the server gave", score(sky.score) + " out of 100");
      // What the score used: cloud on the line of sight, and 0 with the moon down.
      if (sky.cloud_cover !== null) line("Cloud toward the aurora", percent(sky.cloud_cover));
      if (sky.kp_index !== null) line("Kp", sky.kp_index.toFixed(1));
      if (sky.moon_illumination !== null) line("Moonlight", sky.moon_illumination ? percent(sky.moon_illumination * 100) : "None (moon down or new)");
      line("The sky then", sky.reconstructed ? "Looked up later from weather archives" : "Logged by the server that night");
    }
  }

  // ── Correcting what was seen ──────────────────────────────────────────────
  function choices(id, first, words) {
    [["", first]].concat(Object.entries(words)).forEach(function (w) {
      $(id).appendChild(el("option", "", w[1])).value = w[0];
    });
  }
  choices("edit-saw", "Choose", SAW);
  choices("edit-clouds", "Not sure", CLOUDS);
  function editing(on) {
    $("edit").hidden = !on;
    $("edit-bar").hidden = on;
    $("edit-problem").textContent = "";
  }
  // The time as the date box takes it, "2026-10-31T01:31": Swedish writes dates that way.
  function boxed(o) {
    try {
      return new Date(o.observed_at).toLocaleString("sv-SE", {
        dateStyle: "short", timeStyle: "short", timeZone: o.timezone || undefined
      }).replace(" ", "T");
    } catch (e) { return ""; }
  }
  $("edit-open").addEventListener("click", function () {
    // The other reports are tied to what the server logged at that time and place.
    ["edit-where", "edit-when"].forEach(function (id) {
      $(id).parentNode.hidden = !shown.elsewhere;
      $(id).required = shown.elsewhere;
    });
    $("edit-where").value = shown.place;
    $("edit-where").picked = null;
    $("edit-when").value = boxed(shown);
    var saw = (shown.saw_aurora ? "y" : "n") + shown.intensity;
    // A Y or N reply has no strength: "Choose".
    $("edit-saw").value = SAW[saw] ? saw : "";
    $("edit-clouds").value = shown.clouds || "";
    $("edit-note").value = shown.note || "";
    editing(true);
    $("edit-saw").focus();
  });
  $("edit-cancel").addEventListener("click", function () { editing(false); $("edit-open").focus(); });
  $("edit-where").addEventListener("place", function () { $("edit-problem").textContent = ""; });
  $("edit").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var o = shown, button = ev.target.querySelector('button[type="submit"]');
    var saw = $("edit-saw").value;  // "y" or "n", then the strength
    var answer = {
      saw_aurora: saw[0] === "y",
      intensity: Number(saw[1]),
      clouds: $("edit-clouds").value || null,
      note: $("edit-note").value.trim() || null
    };
    var where = $("edit-where").value.trim(), when = $("edit-when").value, picked = $("edit-where").picked;
    var moved = where !== o.place || picked, saved = false;
    if (o.elsewhere && (moved || when !== boxed(o))) {
      // The time is local, so a new place needs it too.  An old one is not looked up again.
      answer.observed_at = when;
      if (moved) {
        answer.location = where;
        answer.spot = picked || undefined;
      }
    }
    button.disabled = true;
    send("PUT", o, JSON.stringify(answer), "").then(function () {
      saved = true;
      return load().catch(function () { throw new Error("Saved. Reload the page to see it."); });
    }).then(function () {
      if (shown !== o) return;
      facts(o);
      editing(false);
      $("edit-problem").textContent = "Saved.";
      $("edit-open").focus();
    }).catch(function (e) {
      var still = function () { return shown === o && !$("edit").hidden; };
      return (e.noPlace && still() ? $("edit-where").offer(where, e.message, still) : Promise.resolve(e.message)).then(function (text) {
        if (shown === o) $("edit-problem").textContent = text;
        else $("message").textContent = (saved ? "" : "Your correction was not saved. ") + text;
      });
    }).then(function () { button.disabled = false; });
  });

  $("delete").addEventListener("click", function () {
    var o = shown;
    if (!confirm("Delete this report, and its photo if it has one? This cannot be undone.")) return;
    this.disabled = true;
    send("DELETE", o, undefined, "").then(function () {
      all = all.filter(function (x) { return x.id !== o.id; });
      draw();
      if (shown === o) $("detail").close();
      $("message").textContent = "Deleted your report of " + when(o) + ".";
    }).catch(function (e) {
      (shown === o ? $("edit-problem") : $("message")).textContent = "Not deleted. " + e.message;
    }).then(function () { $("delete").disabled = false; });
  });

  // ── The report's one photo ────────────────────────────────────────────────
  var shown = null;          // the observation in the detail
  var turn = 0;              // counts what the box was asked to show: a late answer is dropped
  // path: "" for the report, "/photo" for its photo, "/photo/public" for showing it to everyone.
  function send(method, o, body, path) {
    var headers = { Authorization: "Bearer " + token };
    if (typeof body === "string") headers["Content-Type"] = "application/json";
    return fetch("/api/member/observations/" + o.id + path, {
      method: method,
      headers: headers,
      body: body,
      cache: "no-store"
    }).then(function (r) {
      if (r.ok) return r;
      return r.json().catch(function () { return {}; }).then(function (j) {
        var e = new Error(typeof j.detail === "string" ? j.detail : "That did not work (HTTP " + r.status + ").");
        e.noPlace = r.headers.get("X-Place") === "not-found";
        throw e;
      });
    });
  }
  // One request at a time: the server would take two, and the box would not
  // know which answer is the last.
  function busy(on, text) {
    $("photo-file").disabled = $("photo-remove").disabled = $("photo-public").disabled = on;
    $("photo-problem").textContent = text;
  }
  // A server that keeps no photos says photo: null, and the box stays away.
  function photo(o) {
    shown = o;
    var mine = ++turn;
    var img = $("detail-photo");
    img.hidden = true;
    img.removeAttribute("src");
    $("photo-box").hidden = o.photo === null;
    $("photo-remove").hidden = $("photo-share").hidden = !o.photo;
    $("photo-public").checked = o.public;
    $("photo-label").textContent = o.photo ? "Replace the photo" : "Add a photo";
    busy(false, "");
    if (!o.photo) return;
    // Fetched with the token and shown as a data: address: an <img> cannot
    // send the token, and the page's policy allows no blob: images.
    send("GET", o, undefined, "/photo").then(function (r) { return r.blob(); }).then(function (blob) {
      var reader = new FileReader();
      reader.onload = function () {
        if (mine !== turn) return;
        img.src = reader.result;
        img.hidden = false;
      };
      reader.readAsDataURL(blob);
    }).catch(function (e) { if (mine === turn) busy(false, e.message); });
  }
  // After a request for report o: show what is now true, unless the detail
  // has moved on to another report.
  function settle(o, mine, has, text) {
    // A new photo, and no photo, are private again.
    if (has !== null) { o.photo = has; o.public = false; }
    if (mine !== turn) return;
    photo(o);
    busy(false, text);
    // "Remove" hides itself: keep the keyboard somewhere.
    // Not out of a correction being typed.
    if ($("edit").hidden) $("photo-file").focus();
  }
  $("photo-file").addEventListener("change", function () {
    var o = shown, mine = turn, file = this.files[0];
    // Emptied now: picking the same file again after a failure must count.
    this.value = "";
    if (!o || !file) return;
    busy(true, "Sending the photo...");
    shrinkPhoto(file, 0.8).then(function (blob) { return send("PUT", o, blob, "/photo"); }).then(function () {
      settle(o, mine, true, "");
    }, function (e) { settle(o, mine, null, e.message); });
  });
  $("photo-remove").addEventListener("click", function () {
    var o = shown, mine = turn;
    busy(true, "Removing the photo...");
    send("DELETE", o, undefined, "/photo").then(function () {
      settle(o, mine, false, "");
    }, function (e) { settle(o, mine, null, e.message); });
  });
  $("share-about-open").addEventListener("click", function () { $("share-about").showModal(); });
  // A click outside a pop-up closes it (nav.js), but not a report that is
  // being corrected: a slip would lose the correction.
  $("detail").addEventListener("click", function (e) { if ($("edit").hidden) closeOutside.call(this, e); });
  $("share-about").addEventListener("click", closeOutside);
  // Ticking the box is the agreement to the rules, as the line under it says.
  $("photo-public").addEventListener("change", function () {
    var o = shown, mine = turn, on = this.checked;
    busy(true, "");
    send(on ? "PUT" : "DELETE", o, on ? JSON.stringify({ agree: true }) : undefined, "/photo/public").then(function () {
      o.public = on;
      if (mine === turn) busy(false, on ? "Everyone can see this photo now." : "Only you can see this photo now.");
    }, function (e) {
      if (mine !== turn) return;
      $("photo-public").checked = o.public;
      busy(false, e.message);
    });
  });
  $("detail").addEventListener("close", function () { shown = null; turn += 1; });

  function table(rows, empty) {
    var box = $("table");
    box.textContent = "";
    if (!rows.length) { box.appendChild(el("div", "empty", empty)); return; }
    var t = el("table"), head = el("tr");
    ["When", "Where", "What you saw", "Score then", "Note"].forEach(function (h) {
      head.appendChild(el("th", "", h));
    });
    t.appendChild(el("thead")).appendChild(head);
    var body = t.appendChild(el("tbody"));
    rows.forEach(function (o) {
      var tr = body.appendChild(el("tr"));
      // The time opens the detail: a button, so the keyboard reaches it too.
      var open = el("button", "linklike", when(o));
      open.type = "button";
      open.addEventListener("click", function () { detail(o); });
      tr.appendChild(el("td")).appendChild(open);
      tr.appendChild(el("td", "", o.nickname || o.place));
      tr.appendChild(el("td", "", saw(o)));
      tr.appendChild(el("td", "", !o.sky ? "waiting" : o.sky.score === null ? "" : score(o.sky.score)));
      tr.appendChild(el("td", "wrap", o.note || ""));
    });
    box.appendChild(t);
  }

  // All rows, or one place's: the part after # is the place's key on the map
  // (account.js), its coordinates to three decimals.
  function draw() {
    var seen = all.filter(function (o) { return o.saw_aurora; }).length;
    $("count").textContent = all.length + (all.length === 1 ? " report, " : " reports, ") + seen + " with aurora";
    var key = location.hash.slice(1);
    var rows = !key ? all : all.filter(function (o) {
      return o.lat !== null && o.lat.toFixed(3) + "," + o.lon.toFixed(3) === key;
    });
    $("one-place").hidden = !key;
    $("at").textContent = rows.length ? rows[0].nickname || rows[0].place : "";
    table(rows, key ? "No reports at that place." : "No reports yet.");
  }
  // "Show all" and the back button change only the part after #.
  window.addEventListener("hashchange", draw);

  // Read them all, into the objects that are already there: the detail holds one.
  function load() {
    return fetch("/api/member/observations", {
      headers: { Accept: "application/json", Authorization: "Bearer " + token },
      cache: "no-store"
    }).then(function (r) {
      // /account signs out a token that no longer works, and shows the sign-in form.
      if (r.status === 401) { location.replace("/account"); return null; }
      if (!r.ok) throw new Error("That did not work (HTTP " + r.status + ").");
      return r.json();
    }).then(function (list) {
      if (!list) return;
      var old = {};
      all.forEach(function (o) { old[o.id] = o; });
      all = list.map(function (o) { return Object.assign(old[o.id] || {}, o); });
      draw();
    });
  }
  load().catch(function (e) { $("message").textContent = e.message; });
})();
