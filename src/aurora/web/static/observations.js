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
  function when(o) {
    return new Date(o.observed_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  }
  function percent(x) { return Math.round(x) + "%"; }
  // A percent chance with a calibration loaded, else points out of 100: the
  // log does not say which, so it is shown as a bare number.
  function score(x) { return String(Math.round(x)); }

  var all = []; // every observation, newest first

  // One observation in full: what was reported, and the sky the server has for it.
  function detail(o) {
    $("detail-title").textContent = when(o);
    var list = $("detail-list");
    list.textContent = "";
    function line(label, text) {
      list.appendChild(el("dt", "", label));
      list.appendChild(el("dd", "", text));
    }
    line("Where", o.place);
    if (o.lat !== null) line("Coordinates", o.lat.toFixed(2) + ", " + o.lon.toFixed(2));
    line("What you saw", saw(o));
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
    $("detail").showModal();
  }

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
      tr.appendChild(el("td", "", o.place));
      tr.appendChild(el("td", "", saw(o)));
      tr.appendChild(el("td", "", !o.sky ? "waiting" : o.sky.score === null ? "" : score(o.sky.score)));
      tr.appendChild(el("td", "wrap", o.note || ""));
    });
    box.appendChild(t);
  }

  // All rows, or one place's: the part after # is the place's key on the map
  // (account.js), its coordinates to three decimals.
  function draw() {
    var key = location.hash.slice(1);
    var rows = !key ? all : all.filter(function (o) {
      return o.lat !== null && o.lat.toFixed(3) + "," + o.lon.toFixed(3) === key;
    });
    $("one-place").hidden = !key;
    $("at").textContent = rows.length ? rows[0].place : "";
    table(rows, key ? "No reports at that place." : "No reports yet.");
  }
  // "Show all" and the back button change only the part after #.
  window.addEventListener("hashchange", draw);

  fetch("/api/member/observations", {
    headers: { Accept: "application/json", Authorization: "Bearer " + token },
    cache: "no-store"
  }).then(function (r) {
    // /account signs out a token that no longer works, and asks for a new link.
    if (r.status === 401) { location.replace("/account"); return null; }
    if (!r.ok) throw new Error("That did not work (HTTP " + r.status + ").");
    return r.json();
  }).then(function (list) {
    if (!list) return;
    all = list;
    var seen = all.filter(function (o) { return o.saw_aurora; }).length;
    $("count").textContent = all.length + (all.length === 1 ? " report, " : " reports, ") + seen + " with aurora";
    draw();
  }).catch(function (e) { $("message").textContent = e.message; });
})();
