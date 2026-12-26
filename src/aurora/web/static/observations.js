/* Aurora member page: all of my observations, as a table and on a map.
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

  var all = [];       // every observation, newest first
  var view = "table"; // or "map"
  var picked = null;  // the place clicked on the map: {name, rows}
  var map = null;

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
      if (sky.score !== null) line("Chance the server gave", percent(sky.score));
      if (sky.cloud_cover !== null) line("Cloud", percent(sky.cloud_cover));
      if (sky.kp_index !== null) line("Kp", sky.kp_index.toFixed(1));
      if (sky.moon_illumination !== null) line("Moon", percent(sky.moon_illumination * 100) + " lit");
      line("The sky then", sky.reconstructed ? "Looked up later from weather archives" : "Logged by the server that night");
    }
    $("detail").showModal();
  }

  function table(rows, empty) {
    var box = $("table");
    box.textContent = "";
    if (!rows.length) { box.appendChild(el("div", "empty", empty)); return; }
    var t = el("table"), head = el("tr");
    ["When", "Where", "What you saw", "Chance then", "Note"].forEach(function (h) {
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
      tr.appendChild(el("td", "", !o.sky ? "waiting" : o.sky.score === null ? "" : percent(o.sky.score)));
      tr.appendChild(el("td", "wrap", o.note || ""));
    });
    box.appendChild(t);
  }

  // The places reported from, one per spot on the map (about 100 m).
  function places() {
    var byKey = {}, out = [];
    all.forEach(function (o) {
      if (o.lat === null) return;
      var key = o.lat.toFixed(3) + "," + o.lon.toFixed(3);
      if (!byKey[key]) out.push(byKey[key] = { lat: o.lat, lon: o.lon, name: o.place, rows: [] });
      byKey[key].rows.push(o);
    });
    return out;
  }

  // Built the first time the map is shown: Leaflet needs its box on screen.
  function drawMap() {
    map = L.map("places-map", { worldCopyJump: true, minZoom: 2 });
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 10,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).addTo(map);
    var spots = places();
    spots.forEach(function (p) {
      var seen = p.rows.filter(function (o) { return o.saw_aurora; }).length;
      var dot = L.circleMarker([p.lat, p.lon], {
        radius: 8, weight: 2, fillOpacity: 0.6, className: seen ? "obs-dot seen" : "obs-dot"
      });
      // A node, not a string: Leaflet would insert a string as HTML.
      dot.bindTooltip(el("span", "", p.name + ": " + p.rows.length +
        (p.rows.length === 1 ? " report, " : " reports, ") + seen + " with aurora"));
      dot.on("click", function () { picked = p; draw(); });
      dot.addTo(map);
    });
    if (spots.length) {
      map.fitBounds(L.latLngBounds(spots.map(function (p) { return [p.lat, p.lon]; })).pad(0.3), { maxZoom: 8 });
    } else {
      map.setView([52, -105], 3);
    }
  }

  function draw() {
    var onMap = view === "map";
    $("show-table").setAttribute("aria-pressed", String(!onMap));
    $("show-map").setAttribute("aria-pressed", String(onMap));
    $("map-view").hidden = !onMap;
    if (onMap && !map) drawMap();
    $("at").textContent = picked ? picked.name : "";
    if (!onMap) table(all, "No reports yet.");
    else table(picked ? picked.rows : [], all.length ? "Click a place on the map for its reports." : "No reports yet.");
  }
  $("show-table").addEventListener("click", function () { view = "table"; draw(); });
  $("show-map").addEventListener("click", function () { view = "map"; draw(); });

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
