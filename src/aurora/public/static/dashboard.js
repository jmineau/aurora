/* Aurora dashboard.  Plain JS + Leaflet from a CDN; no build step.
   Reads only /api/public/*.  All text goes in through textContent. */
(function () {
  "use strict";

  var REFRESH_MS = 5 * 60 * 1000;
  var SVG = "http://www.w3.org/2000/svg";

  // Map layers: each is one field of the grid, drawn with a one-hue sequential
  // ramp in five steps.  Light surface: more = darker; dark surface: more =
  // lighter (separately chosen steps, not an inverted ramp).
  var LAYERS = {
    score: {
      title: function (g) { return g && g.calibrated ? "Chance of seeing it now (%)" : "Visibility score now (0–100)"; },
      bins: [1, 10, 25, 50, 75], labels: ["1+", "10+", "25+", "50+", "75+"],
      note: "No colour: under 1 (daylight, cloud or no aurora).",
      value: function (g, i, j) { return g.score[i][j]; },
      light: ["#dadaeb", "#bcbddc", "#9e9ac8", "#756bb1", "#54278f"],
      dark: ["#3b2c6e", "#55409b", "#7560c2", "#9f8ce0", "#d6ccfa"]
    },
    aurora: {
      title: function () { return "Aurora above the horizon (OVATION %)"; },
      bins: [1, 10, 25, 50, 75], labels: ["1+", "10+", "25+", "50+", "75+"],
      note: "The aurora probability that clears the poleward horizon, before cloud, moon or daylight.",
      value: function (g, i, j) { return g.aurora[i][j]; },
      light: ["#c7e9c0", "#a1d99b", "#74c476", "#31a354", "#006d2c"],
      dark: ["#0f4a2a", "#1a6e3c", "#2a9552", "#52c47a", "#a5f0bf"]
    },
    cloud: {
      title: function () { return "Cloud cover (%)"; },
      bins: [10, 30, 50, 70, 90], labels: ["10+", "30+", "50+", "70+", "90+"],
      note: "No colour: clear sky (under 10%).",
      value: function (g, i, j) { return g.cloud[i][j]; },
      light: ["#e3e5e8", "#c5c9cf", "#9da3ab", "#6e757e", "#434a53"],
      dark: ["#30353c", "#4a5059", "#6b727c", "#979ea8", "#d0d5db"]
    },
    dark: {
      title: function () { return "Darkness (sun below the horizon)"; },
      bins: [0.01, 0.25, 0.5, 0.75, 1], labels: ["dusk", "", "", "", "night"],
      note: "No colour: daylight. Full night is the sun 18° below the horizon.",
      value: function (g, i, j) { return g.dark[i][j]; },
      light: ["#c6dbef", "#9ecae1", "#6baed6", "#3182bd", "#08519c"],
      dark: ["#12305c", "#1c4a85", "#2f6bb0", "#5c97d6", "#a9cdf2"]
    },
    bortle: {
      title: function () { return "Light pollution (Bortle 1–9)"; },
      bins: [3, 4, 5, 6, 7], labels: ["3+", "4+", "5+", "6+", "7+"],
      note: "No colour: dark sky (Bortle under 3). Sky glow modelled from night lights, about 10 km per pixel.",
      value: function (g, i, j) { return g.bortle[i][j]; },
      light: ["#fee6ce", "#fdd0a2", "#fdae6b", "#e6550d", "#a63603"],
      dark: ["#5a2a08", "#84400f", "#b35c18", "#e08a3c", "#fbc98f"]
    },
    moon: {
      title: function () { return "Moonlight (%)"; },
      bins: [1, 20, 40, 60, 80], labels: ["1+", "20+", "40+", "60+", "80+"],
      note: "No colour: the moon is down or new. Lit fraction of the moon, scaled by its height in the sky.",
      value: function (g, i, j) { return g.moon[i][j]; },
      light: ["#fff3b0", "#fde27a", "#f5c63c", "#d49a12", "#9a6a00"],
      dark: ["#4d3a05", "#75590a", "#a37e14", "#d4ac3a", "#f7dd8a"]
    },
    aod: {
      title: function () { return "Haze and smoke (aerosol optical depth)"; },
      bins: [0.1, 0.2, 0.4, 0.7, 1], labels: ["0.1+", "0.2+", "0.4+", "0.7+", "1+"],
      note: "No colour: clean air (under 0.1).",
      value: function (g, i, j) { return g.aod[i][j]; },
      light: ["#f0e0d6", "#e0bfae", "#c99882", "#a56c55", "#75422f"],
      dark: ["#40261c", "#613a2b", "#86553f", "#b3806a", "#e0bba9"]
    },
    elevation: {
      title: function () { return "Ground elevation (m)"; },
      bins: [250, 500, 1000, 1500, 2500], labels: ["250+", "500+", "1000+", "1500+", "2500+"],
      note: "No colour: under 250 m. Higher ground has less air to look through. About 10 km per pixel.",
      value: function (g, i, j) { return g.elevation[i][j]; },
      light: ["#d9f0ea", "#a8dccf", "#6cc0ae", "#2f9384", "#0b5f55"],
      dark: ["#0c3d37", "#14605a", "#23877c", "#55b8aa", "#a8e6da"]
    },
    horizon: {
      title: function () { return "Terrain blocking the view toward the pole (°)"; },
      bins: [0.5, 1, 2, 4, 7], labels: ["0.5+", "1+", "2+", "4+", "7+"],
      note: "No colour: open horizon. Typical height of the terrain 2–20 km toward the pole, about 10 km per pixel; one valley or summit can differ a lot.",
      value: function (g, i, j) { return 0; },   // the coarse grid assumes a flat horizon
      light: ["#f3d9e6", "#e5b3cf", "#d184b2", "#b0508f", "#7a2a63"],
      dark: ["#4a1a3c", "#6e2a5a", "#96447e", "#c275a8", "#e8b5d6"]
    }
  };
  var FACTOR_LABELS = {
    daylight: "daylight", ovation: "little aurora in view", kp: "low geomagnetic activity",
    cloud: "cloud", aod: "haze or smoke", elev: "low elevation", moon: "moonlight",
    lp: "light pollution", pwv: "humidity", horiz: "terrain toward the pole"
  };

  var $ = function (id) { return document.getElementById(id); };
  var css = function (name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); };
  var theme = function () { return document.documentElement.dataset.theme === "dark" ? "dark" : "light"; };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function svg(tag, attrs) {
    var n = document.createElementNS(SVG, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }
  function coord(lat, lon) {
    return Math.abs(lat).toFixed(1) + "°" + (lat >= 0 ? "N" : "S") + ", " +
           Math.abs(lon).toFixed(1) + "°" + (lon >= 0 ? "E" : "W");
  }
  function clock(iso) { return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); }
  function ago(iso) {
    var m = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
    if (m < 1) return "just now";
    if (m < 60) return m + " min ago";
    return Math.round(m / 60) + " h ago";
  }

  // ── Map ────────────────────────────────────────────────────────────────────
  var map = L.map("map", { preferCanvas: true, worldCopyJump: true, minZoom: 2, zoomSnap: 0.5 })
    .setView([52, -105], 3);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 10,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
  }).addTo(map);

  var ovalLayer = L.layerGroup().addTo(map);
  var gridLayer = L.layerGroup().addTo(map);
  var nearLayer = L.layerGroup().addTo(map);
  var marker = null;
  var lpOverlay = null;      // a raster image, shown instead of cells on the layers that have one
  var state = { grid: null, oval: null, layer: "score", fitted: false, point: null, near: null, noRaster: {} };
  var LP_BOUNDS = [[-75, -180], [75, 180]];
  var RASTERS = { bortle: "lightpollution.png", elevation: "elevation.png", horizon: "horizon.png" };
  var KM_PER_DEG = 111.195;

  // True when the current layer is drawn from a raster image.
  function rasterLayer() { return !!RASTERS[state.layer] && !state.noRaster[state.layer]; }

  function drawRaster() {
    if (lpOverlay) { lpOverlay.remove(); lpOverlay = null; }
    if (!rasterLayer()) return;
    var name = state.layer;
    lpOverlay = L.imageOverlay("/api/public/" + RASTERS[name] + "?theme=" + theme(), LP_BOUNDS,
      { opacity: 0.75, interactive: false, className: "raster" });
    lpOverlay.on("error", function () {      // no raster on this server: fall back to the cells
      state.noRaster[name] = true;
      LAYERS[name].note = LAYERS[name].note.split(". ")[0] + (name === "horizon"
        ? ". This server has no terrain data for the map; a point check still measures it."
        : ". Typical value for each map cell.");
      drawAll();
    });
    lpOverlay.addTo(map);
  }

  // Bounds of the fine grid, or null: coarse cells under it are not drawn.
  function nearBounds() {
    var n = state.near;
    if (!n || !n.sites.length) return null;
    var lats = n.sites.map(function (s) { return s.lat; }), lons = n.sites.map(function (s) { return s.lon; });
    return L.latLngBounds([Math.min.apply(null, lats), Math.min.apply(null, lons)],
                          [Math.max.apply(null, lats), Math.max.apply(null, lons)]);
  }

  function driveText(min) {
    return min < 60 ? min + " min" : Math.floor(min / 60) + "h" + ("0" + min % 60).slice(-2);
  }

  function spotText(s) { return s.spot_lat.toFixed(1) + ", " + s.spot_lon.toFixed(1); }

  function drawNear() {
    var n = state.near, layer = LAYERS[state.layer];
    nearLayer.clearLayers();
    if (!n) return;
    var hl = n.spacing_km / KM_PER_DEG / 2;
    n.sites.forEach(function (s) {
      var hw = hl / Math.cos(s.lat * Math.PI / 180);
      var color = rasterLayer() ? null : rampColor(layer, s[state.layer]);
      var rect = L.rectangle([[s.lat - hl, s.lon - hw], [s.lat + hl, s.lon + hw]], color
        ? { stroke: false, fillColor: color, fillOpacity: 0.8 }
        : { stroke: false, fillOpacity: 0 });
      rect.bindTooltip(function () {
        var box = el("div"), head = el("div");
        head.appendChild(el("b", null, String(s.score)));
        head.appendChild(document.createTextNode((n.calibrated ? "% chance" : " / 100") + " · " +
          driveText(s.drive_minutes) + " " + s.bearing));
        box.appendChild(head);
        box.appendChild(el("div", null, "Cloud " + s.cloud + "% · Bortle " + s.bortle.toFixed(1) + " · " + s.elevation +
          " m · horizon " + s.horizon.toFixed(1) + "°"));
        box.appendChild(el("div", null, "Best viewpoint in this cell: " + spotText(s)));
        return box;
      }, { sticky: true, className: "cell-tip", direction: "top" });
      rect.addTo(nearLayer);
    });
    // Outline of the searched area.
    L.circle([n.lat, n.lon], { radius: n.drive_minutes / 60 * 80 / 1.4 * 1000, color: css("--text"),
      weight: 1, dashArray: "4 4", fill: false, interactive: false }).addTo(nearLayer);
  }

  function drawAll() { drawLegend(); drawRaster(); drawGrid(); drawNear(); }

  function rampColor(layer, value) {
    var step = 0;
    for (var i = 0; i < layer.bins.length; i++) if (value >= layer.bins[i]) step = i + 1;
    return step ? layer[theme()][step - 1] : null;
  }

  function cellWhy(g, i, j) {
    if (g.dark[i][j] <= 0) return "Daylight";
    if (g.aurora[i][j] < 1) return "No aurora in view";
    if (g.cloud[i][j] >= 80) return "Cloudy";
    return g.dark[i][j] < 1 ? "Twilight" : "";
  }

  function cellTip(g, i, j) {
    var box = el("div");
    var head = el("div");
    head.appendChild(el("b", null, String(g.score[i][j])));
    head.appendChild(document.createTextNode(g.calibrated ? "% chance" : " / 100"));
    var why = cellWhy(g, i, j);
    if (why) head.appendChild(document.createTextNode(" · " + why));
    box.appendChild(head);
    box.appendChild(el("div", null, "Aurora in view " + g.aurora[i][j] + "% · cloud " + g.cloud[i][j] + "%"));
    box.appendChild(el("div", null, coord(g.lats[i], g.lons[j]) + " · click for a full check"));
    return box;
  }

  function drawGrid() {
    var g = state.grid, layer = LAYERS[state.layer];
    gridLayer.clearLayers();
    if (!g) return;
    var hl = g.lat_step / 2, hw = g.lon_step / 2, fine = nearBounds();
    for (var i = 0; i < g.lats.length; i++) {
      for (var j = 0; j < g.lons.length; j++) {
        var color = rasterLayer() ? null : rampColor(layer, layer.value(g, i, j));
        var bounds = [[g.lats[i] - hl, g.lons[j] - hw], [g.lats[i] + hl, g.lons[j] + hw]];
        if (fine && fine.intersects(bounds)) continue;   // the fine grid covers this cell
        // Uncoloured cells keep an invisible hit area, so hovering still says why.
        var rect = L.rectangle(bounds, color
          ? { stroke: true, color: css("--surface"), weight: 1, opacity: 0.6, fillColor: color, fillOpacity: 0.72 }
          : { stroke: false, fillOpacity: 0 });
        rect.bindTooltip(cellTip.bind(null, g, i, j), { sticky: true, className: "cell-tip", direction: "top" });
        rect.addTo(gridLayer);
      }
    }
    if (!state.fitted && !state.point) {
      state.fitted = true;
      map.fitBounds([[g.lats[0] - hl, g.lons[0] - hw],
                     [g.lats[g.lats.length - 1] + hl, g.lons[g.lons.length - 1] + hw]]);
    }
  }

  function drawOval() {
    var o = state.oval;
    ovalLayer.clearLayers();
    if (!o || !$("oval-toggle").checked) return;
    var color = css("--oval");
    o.cells.forEach(function (c) {
      var lat = c[0], lon = c[1], p = c[2];
      L.rectangle([[Math.max(lat - 0.5, -90), lon - 0.5], [Math.min(lat + o.step_deg - 0.5, 90), lon + o.step_deg - 0.5]], {
        stroke: false, fillColor: color, fillOpacity: 0.12 + 0.45 * Math.min(p, 100) / 100, interactive: false
      }).addTo(ovalLayer);
    });
  }

  function drawLegend() {
    var layer = LAYERS[state.layer], ramp = $("ramp");
    $("legend-title").textContent = layer.title(state.grid);
    $("legend-note").textContent = layer.note;
    ramp.textContent = "";
    for (var i = 0; i < 5; i++) {
      var d = el("div");
      var sw = el("i");
      sw.style.background = layer[theme()][i];
      d.appendChild(sw);
      d.appendChild(document.createTextNode(layer.labels[i] || " "));
      ramp.appendChild(d);
    }
  }

  Array.prototype.forEach.call(document.querySelectorAll(".seg"), function (btn) {
    btn.addEventListener("click", function () {
      state.layer = btn.dataset.layer;
      Array.prototype.forEach.call(document.querySelectorAll(".seg"), function (b) {
        b.setAttribute("aria-checked", b === btn ? "true" : "false");
      });
      drawAll();
    });
  });
  $("oval-toggle").addEventListener("change", drawOval);

  // ── Header ─────────────────────────────────────────────────────────────────
  function showConditions(c) {
    $("member-link").hidden = !c.member_page;
    $("kp").textContent = c.kp.value.toFixed(1);
    $("kp-level").textContent = c.kp.level;
    var edge = c.ovation.north_edge_lat;
    $("edge").textContent = edge === null ? "–" : Math.round(edge) + "°N";
    $("edge-note").textContent = edge === null ? "no oval above 10%" : "peak " + Math.round(c.ovation.north_max_pct) + "%";
    $("model").textContent = c.calibration.active ? "Calibrated" : "Heuristic";
    $("model-note").textContent = c.calibration.active
      ? "fitted to " + c.calibration.n_samples + " reports"
      : "not yet fitted to sightings";
    $("about-model").textContent = c.calibration.active
      ? "This server's scores are fitted to " + c.calibration.n_samples + " real sighting reports, so a score reads as a percent chance."
      : "This server has not yet been fitted to real sightings, so the score is a hand-tuned 0–100 index, not a true percent chance. Treat it as a ranking: higher is better.";
  }

  function showUpdated() {
    var g = state.grid;
    if (!g) return;
    $("updated").textContent = "Updated " + clock(g.computed_at) + " (" + ago(g.computed_at) + ")" +
      (g.stale ? " · stale" : "");
    $("updated").title = "Grid computed " + new Date(g.computed_at).toLocaleString() +
      "; OVATION forecast for " + new Date(g.forecast_time).toLocaleString() +
      "; cloud forecast fetched " + new Date(g.weather_at).toLocaleString();
  }

  function banner(text, isError) {
    var b = $("banner");
    b.hidden = !text;
    b.textContent = text || "";
    b.className = "banner" + (isError ? " error" : "");
  }

  // ── Best spots ─────────────────────────────────────────────────────────────
  function showSpots() {
    var g = state.grid, list = $("spots");
    list.textContent = "";
    if (!g) return;
    var cells = [], night = 0;
    for (var i = 0; i < g.lats.length; i++) {
      for (var j = 0; j < g.lons.length; j++) {
        if (g.dark[i][j] > 0) night++;
        if (g.score[i][j] >= 1) cells.push({ i: i, j: j, s: g.score[i][j] });
      }
    }
    cells.sort(function (a, b) { return b.s - a.s; });
    if (!cells.length) {
      list.appendChild(el("li", "hint", night === 0
        ? "It is daylight across the whole map. Check back after dusk."
        : "Nothing scores above 1 right now: the oval is too far poleward or it is cloudy where it is dark."));
      return;
    }
    cells.slice(0, 5).forEach(function (c) {
      var li = el("li"), b = el("button", "spot");
      b.type = "button";
      b.appendChild(el("b", null, String(c.s)));
      b.appendChild(el("span", null, coord(g.lats[c.i], g.lons[c.j]) + " · cloud " + g.cloud[c.i][c.j] + "%"));
      b.addEventListener("click", function () { selectPoint(g.lats[c.i], g.lons[c.j], true); });
      li.appendChild(b);
      list.appendChild(li);
    });
  }

  // ── Kp chart ───────────────────────────────────────────────────────────────
  function drawKp(o) {
    var box = $("kp-chart");
    box.textContent = "";
    var steps = o.steps;
    if (!steps.length) { box.appendChild(el("p", "hint", "No Kp data.")); return; }
    var W = 312, H = 120, L0 = 18, R0 = 4, T0 = 6, B0 = 18;
    var pw = W - L0 - R0, ph = H - T0 - B0, bw = pw / steps.length;
    var y = function (kp) { return T0 + ph - Math.min(kp, 9) / 9 * ph; };
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Bar chart of 3-hourly planetary Kp: the last three days observed and NOAA's forecast" });
    [0, 3, 6, 9].forEach(function (k) {
      root.appendChild(svg("line", { x1: L0, x2: W - R0, y1: y(k), y2: y(k), "class": "grid" }));
      var t = svg("text", { x: L0 - 4, y: y(k) + 3, "text-anchor": "end" });
      t.textContent = k;
      root.appendChild(t);
    });
    root.appendChild(svg("line", { x1: L0, x2: W - R0, y1: y(5), y2: y(5), "class": "storm" }));

    var tip = el("div", "chart-tip");
    tip.hidden = true;
    var lastDay = "";
    steps.forEach(function (s, i) {
      var t0 = new Date(s.time), x = L0 + i * bw;
      var day = t0.toLocaleDateString([], { weekday: "short" });
      if (day !== lastDay) {
        if (lastDay !== "" && x + 22 < W) {
          var lab = svg("text", { x: x + 1, y: H - 5 });
          lab.textContent = day;
          root.appendChild(lab);
          root.appendChild(svg("line", { x1: x, x2: x, y1: T0 + ph, y2: T0 + ph + 4, "class": "grid" }));
        }
        lastDay = day;
      }
      var predicted = s.kind === "predicted";
      var h = Math.max(T0 + ph - y(s.kp), 1);
      var bar = svg("rect", { x: x + 1, y: T0 + ph - h, width: Math.max(bw - 2, 1), height: h, rx: 1,
        "class": "bar" + (predicted ? " predicted" : "") });
      // Hit target is the full column, wider and taller than the bar.
      var hit = svg("rect", { x: x, y: T0, width: bw, height: ph, "class": "hit" });
      var show = function () {
        tip.textContent = "Kp " + s.kp.toFixed(1) + " · " + s.kind + " · " +
          t0.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
        tip.style.left = ((x + bw / 2) / W * 100) + "%";
        tip.style.top = ((T0 + ph - h) / H * 100) + "%";
        tip.hidden = false;
        bar.classList.add("on");
      };
      var hide = function () { tip.hidden = true; bar.classList.remove("on"); };
      hit.addEventListener("mouseenter", show);
      hit.addEventListener("mouseleave", hide);
      hit.addEventListener("click", show);
      root.appendChild(hit);
      root.appendChild(bar);
      bar.style.pointerEvents = "none";
    });
    // "Now" marker.
    var first = new Date(steps[0].time).getTime(), span = 3 * 3600 * 1000;
    var nx = L0 + (new Date(o.now).getTime() - first) / span * bw;
    if (nx >= L0 && nx <= W - R0) {
      root.appendChild(svg("line", { x1: nx, x2: nx, y1: T0 - 2, y2: T0 + ph, "class": "now" }));
      var nt = svg("text", { x: nx, y: T0 - 3, "text-anchor": "middle" });
      nt.textContent = "now";
      root.appendChild(nt);
    }
    box.appendChild(root);
    box.appendChild(tip);
  }

  // ── Data ───────────────────────────────────────────────────────────────────
  function getJSON(url) {
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      if (!r.ok) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          var err = new Error(typeof body.detail === "string" ? body.detail : "Request failed (" + r.status + ")");
          err.status = r.status;
          err.retryAfter = Number(r.headers.get("Retry-After")) || 60;   // seconds
          throw err;
        });
      }
      return r.json();
    });
  }

  // The wait is a minute, or up to a day once a daily budget is spent.
  function busy(what, err) {
    var min = Math.ceil(err.retryAfter / 60);
    return what + " is busy. Try again in " + (min < 2 ? "a minute"
      : min < 120 ? min + " minutes" : "about " + Math.round(min / 60) + " hours") + ".";
  }

  var retryTimer = null;

  function refresh() {
    loadPhotos();   // on its own: a server without photos is no problem to report
    var problems = [];
    var note = function (what) { return function (e) { problems.push(what + ": " + e.message); }; };
    return Promise.all([
      getJSON("/api/public/conditions").then(showConditions).catch(note("Conditions")),
      getJSON("/api/public/grid").then(function (g) {
        state.grid = g; drawAll(); showUpdated(); showSpots();
      }).catch(note("Map")),
      getJSON("/api/public/oval").then(function (o) { state.oval = o; drawOval(); }).catch(note("Oval")),
      getJSON("/api/public/kp-outlook").then(drawKp).catch(function (e) {
        $("kp-chart").textContent = "";
        $("kp-chart").appendChild(el("p", "hint", e.message));
      })
    ]).then(function () {
      if (problems.length) {
        banner(problems[0], true);
        if (!state.grid) {
          // First visit after a restart: the server paces its first build. Try again soon.
          clearTimeout(retryTimer);
          retryTimer = setTimeout(refresh, 30 * 1000);
          $("updated").textContent = "No data";
          $("spots").textContent = "";
          $("spots").appendChild(el("li", "hint", "The map data is unavailable right now."));
        }
      } else {
        banner(state.grid && state.grid.stale ? "Live data is unavailable; showing the last good map." : "");
      }
    });
  }

  // ── Point readout ──────────────────────────────────────────────────────────
  function row(dl, label, value, fraction) {
    dl.appendChild(el("dt", null, label));
    var m = el("div", "meter");
    var bar = el("i");
    bar.style.width = Math.round(Math.max(0, Math.min(1, fraction)) * 100) + "%";
    m.appendChild(bar);
    m.title = "Factor " + fraction.toFixed(2) + " (1 = no penalty)";
    dl.appendChild(m);
    dl.appendChild(el("dd", null, value));
  }

  function showMessage(text) {
    var body = $("readout-body");
    body.textContent = "";
    body.appendChild(el("p", "hint", text));
  }

  function showPoint(p, label) {
    var body = $("readout-body");
    body.textContent = "";
    body.appendChild(el("p", "where", (label ? label + " · " : "") + coord(p.lat, p.lon) + " · " + clock(p.checked_at)));
    var score = el("div", "score", String(Math.round(p.visibility_score)));
    score.appendChild(el("small", null, p.calibrated ? "% chance" : " / 100"));
    body.appendChild(score);
    var f = p.factors;
    body.appendChild(el("div", "why",
      p.visibility_score >= 50 ? "Good odds right now. Look toward the pole."
        : "Held back most by " + (FACTOR_LABELS[p.limiting_factor] || p.limiting_factor) + "."));
    var dl = el("dl", "factors");
    row(dl, "Darkness", f.dark >= 1 ? "night" : f.dark <= 0 ? "day" : "twilight", f.dark);
    row(dl, "Aurora in view", Math.round(p.ovation_probability) + "%" +
      (p.aurora_elevation_deg !== null ? " at " + Math.round(p.aurora_elevation_deg) + "° up" : ""), f.ovation);
    row(dl, "Kp", p.kp_index.toFixed(1), f.kp);
    row(dl, "Cloud", Math.round(p.cloud_cover_pct) + "% / " + Math.round(p.cloud_poleward_pct) + "% poleward", f.cloud);
    row(dl, "Moonlight", Math.round(p.moon_effective * 100) + "%", f.moon);
    row(dl, "Light pollution", "Bortle " + Math.round(p.bortle), f.lp);
    row(dl, "Haze (AOD)", p.aod_550nm.toFixed(2), f.aod);
    row(dl, "Terrain", Math.round(p.horizon_deg) + "° horizon", f.horiz);
    row(dl, "Elevation", Math.round(p.elevation_m) + " m", f.elev);
    body.appendChild(dl);
    var night = el("div", "tonight");
    night.appendChild(el("p", "hint", "Loading tonight's outlook…"));
    body.appendChild(night);
    loadTonight(p, night);
    body.appendChild(el("p", "fine", "Bars show each factor from 0 to 1: a full bar means no penalty. " +
      (p.calibrated ? "The score is a fitted probability." : "The score is a heuristic index, not yet a calibrated probability.")));
    var actions = el("div", "actions");
    var share = el("button", "btn", "Copy link");
    share.type = "button";
    share.addEventListener("click", function () {
      var done = function (ok) { share.textContent = ok ? "Link copied" : "Copy the address bar"; };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(location.href).then(function () { done(true); }, function () { done(false); });
      } else { done(false); }
    });
    var clear = el("button", "btn", "Clear");
    clear.type = "button";
    clear.addEventListener("click", clearPoint);
    var near = el("button", "btn", "Best spots within 3 h");
    near.type = "button";
    near.addEventListener("click", function () { loadNear(p.lat, p.lon, label); });
    actions.appendChild(near);
    actions.appendChild(share);
    actions.appendChild(clear);
    body.appendChild(actions);
  }

  // ── Tonight: hourly outlook for the coming night ───────────────────────────
  function hourText(iso, tz) {
    var opts = { hour: "numeric" };
    if (tz) opts.timeZone = tz;
    try { return new Date(iso).toLocaleTimeString([], opts); }
    catch (e) { return new Date(iso).toLocaleTimeString([], { hour: "numeric" }); }
  }

  function showTonight(t, box) {
    box.textContent = "";
    box.appendChild(el("h3", "sec", "Tonight, hour by hour"));
    if (!t.hours.length) {
      box.appendChild(el("p", "hint", "The sun does not set here in the next 24 hours."));
      return;
    }
    box.appendChild(el("p", "why", t.best
      ? "Best around " + hourText(t.best, t.timezone) + "."
      : "No hour scores above 1 tonight."));
    var top = Math.max.apply(null, t.hours.map(function (h) { return h.score; }));
    var chart = el("ol", "night");
    t.hours.forEach(function (h) {
      var li = el("li", h.time === t.best ? "best" : null);
      li.title = hourText(h.time, t.timezone) + ": " + h.score + (t.calibrated ? "%" : " / 100") +
        " · Kp " + h.kp.toFixed(1) + " · aurora in view " + h.aurora + "% · cloud " + h.cloud +
        "% · moonlight " + h.moon + "%" + (h.dark < 1 ? " · twilight" : "");
      li.appendChild(el("b", null, String(h.score)));
      var bar = el("i");
      // Bars share the night's own scale (at least 0–10) so a quiet night is still readable.
      bar.style.height = Math.max(2, Math.round(h.score / Math.max(top, 10) * 40)) + "px";
      li.appendChild(bar);
      li.appendChild(el("span", null, hourText(h.time, t.timezone).replace(/\s/g, "").toLowerCase()));
      chart.appendChild(li);
    });
    box.appendChild(chart);
    box.appendChild(el("p", "fine", "Local time at the point. An outlook from NOAA's 3-hourly Kp forecast and " +
      "the hourly cloud forecast: rougher than the score above, which uses the live aurora map."));
  }

  function loadTonight(p, box) {
    var token = state.point;
    getJSON("/api/public/tonight?lat=" + p.lat + "&lon=" + p.lon).then(function (t) {
      if (state.point === token) showTonight(t, box);
    }).catch(function (err) {
      if (state.point !== token) return;
      box.textContent = "";
      box.appendChild(el("p", "hint", err.status === 429
        ? busy("Tonight's outlook", err) : "No outlook for tonight: " + err.message));
    });
  }

  // ── Nearby: the fine grid within a 3 h drive ───────────────────────────────
  function showNear(origin) {
    var n = state.near, list = $("near");
    $("near-sec").hidden = !n;
    list.textContent = "";
    if (!n) return;
    $("near-title").textContent = "Best within a 3 h drive of " + (origin || coord(n.lat, n.lon));
    var good = n.sites.filter(function (s) { return s.score >= 1; })
      .sort(function (a, b) { return b.score - a.score || a.drive_minutes - b.drive_minutes; });
    if (!good.length) {
      var dark = n.sites.some(function (s) { return s.dark > 0; });
      list.appendChild(el("li", "hint", dark
        ? "Nothing scores above 1 here right now. The Cloud and Light pollution layers still show where the sky is best."
        : "It is daylight here. The Cloud and Light pollution layers still show where the sky will be best."));
      return;
    }
    good.slice(0, 5).forEach(function (s) {
      var li = el("li"), b = el("button", "spot");
      b.type = "button";
      b.appendChild(el("b", null, String(s.score)));
      b.appendChild(el("span", null, spotText(s) + " · " + driveText(s.drive_minutes) + " " + s.bearing +
        " · cloud " + s.cloud + "% · Bortle " + Math.round(s.bortle) + " · horizon " + Math.round(s.horizon) + "°"));
      b.addEventListener("click", function () { selectPoint(s.spot_lat, s.spot_lon, false); });
      li.appendChild(b);
      list.appendChild(li);
    });
  }

  function loadNear(lat, lon, origin) {
    $("near-sec").hidden = false;
    $("near-title").textContent = "Best within a 3 h drive";
    $("near").textContent = "";
    $("near").appendChild(el("li", "hint", "Scoring the area around " + coord(lat, lon) + "…"));
    getJSON("/api/public/nearby?lat=" + lat + "&lon=" + lon).then(function (n) {
      state.near = n;
      drawGrid(); drawNear(); showNear(origin);
      var b = nearBounds();
      if (b) map.fitBounds(b.pad(0.1));
    }).catch(function (err) {
      $("near").textContent = "";
      $("near").appendChild(el("li", "hint", err.status === 429
        ? busy("The nearby search", err) : "Could not score this area: " + err.message));
    });
  }

  function clearPoint() {
    state.point = null;
    state.near = null;
    drawGrid(); drawNear(); showNear();
    if (marker) { marker.remove(); marker = null; }
    history.replaceState(null, "", location.pathname + location.search);
    showMessage("Click the map, search for a place or use your location to see the score there and what limits it.");
  }

  function selectPoint(lat, lon, pan, label) {
    lat = Math.round(lat * 10) / 10;
    lon = Math.round((((lon + 180) % 360 + 360) % 360 - 180) * 10) / 10;
    state.point = { lat: lat, lon: lon };
    if (marker) marker.remove();
    marker = L.circleMarker([lat, lon], { radius: 7, weight: 2, color: css("--text"), fillColor: css("--surface"), fillOpacity: 1, interactive: false }).addTo(map);
    if (pan) map.setView([lat, lon], Math.max(map.getZoom(), 5));
    history.replaceState(null, "", "#" + lat + "," + lon);
    showMessage("Checking " + coord(lat, lon) + "…");
    var token = state.point;
    getJSON("/api/public/point?lat=" + lat + "&lon=" + lon).then(function (p) {
      if (state.point === token) showPoint(p, label);
    }).catch(function (err) {
      if (state.point !== token) return;
      showMessage(err.status === 429 ? busy("The point check", err) : "Could not check this point: " + err.message);
    });
    if (window.matchMedia("(max-width: 800px)").matches) $("readout").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  map.on("click", function (e) { var ll = e.latlng.wrap(); selectPoint(ll.lat, ll.lng, false); });

  // ── Search and location ────────────────────────────────────────────────────
  function searchMsg(text) { $("search-msg").textContent = text || ""; }

  $("search").addEventListener("submit", function (e) {
    e.preventDefault();
    var q = $("q").value.trim();
    if (q.length < 2) return;
    var ll = /^(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)$/.exec(q);   // "lat, lon": no lookup needed
    if (ll) {
      if (Math.abs(+ll[1]) > 90 || Math.abs(+ll[2]) > 180) { searchMsg("Latitude is ±90, longitude ±180."); return; }
      searchMsg("");
      selectPoint(+ll[1], +ll[2], true);
      return;
    }
    searchMsg("Searching…");
    getJSON("/api/public/locate?q=" + encodeURIComponent(q)).then(function (r) {
      searchMsg("");
      selectPoint(r.lat, r.lon, true, q);
    }).catch(function (err) {
      searchMsg(err.status === 429 ? busy("The place search", err) + " You can still enter lat, lon." : err.message);
    });
  });

  $("locate-me").addEventListener("click", function () {
    if (!navigator.geolocation) { searchMsg("This browser cannot share a location."); return; }
    searchMsg("Asking your device for its location…");
    navigator.geolocation.getCurrentPosition(function (pos) {
      searchMsg("");
      // Rounded to 0.1° (about 10 km) before it leaves the browser.
      selectPoint(pos.coords.latitude, pos.coords.longitude, true, "Your location");
    }, function () {
      searchMsg("Location was not shared. Search for a place or click the map instead.");
    }, { maximumAge: 600000, timeout: 15000 });
  });

  // ── Photos that members share ──────────────────────────────────────────────
  // One soft patch per place.  A place is the centre of a square of about
  // 50 km (the server blurs it), so the photos of one square share a patch.
  var photoLayer = L.layerGroup().addTo(map);
  var photos = [];
  // The member page's words for what was seen (observations.js).
  var SAW = ["Saw nothing", "Only the camera saw it", "Faint, by eye", "Plain glow, easy to see", "Rays, pillars or movement"];
  function caption(p) {
    // As on the member page: a Y reply has no strength and counts as faint.
    var step = !p.saw_aurora ? (p.intensity === 1 ? 1 : 0) : (p.intensity || 1) + 1;
    return new Date(p.observed_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) +
      ". " + SAW[step] + (p.kp === null ? "." : ". Kp " + p.kp.toFixed(1) + ".");
  }
  function source(p, small) { return "/api/public/photos/" + p.name + (small ? "_s.jpg" : ".jpg"); }
  function showOne(p, alone) {
    $("photos-grid").hidden = true;
    $("photo-one").hidden = false;
    $("photo-back").hidden = alone;
    // Emptied first: the last picture must not stand under the new caption.
    $("photo-big").removeAttribute("src");
    $("photo-big").src = source(p, false);
    $("photo-caption").textContent = caption(p);
    if (!alone) $("photo-back").focus();
  }
  function showPhotos(group) {
    var grid = $("photos-grid");
    grid.textContent = "";
    grid.hidden = false;
    $("photo-one").hidden = true;
    $("photo-big").removeAttribute("src");
    var at = group[0];
    $("photos-title").textContent = (group.length === 1 ? "1 photo near " : group.length + " photos near ") + coord(at.lat, at.lon);
    group.forEach(function (p) {
      var open = el("button", "photo-thumb");
      open.type = "button";
      var img = open.appendChild(el("img"));
      img.loading = "lazy";
      img.alt = "Photo of the sky. " + caption(p);
      img.src = source(p, true);
      open.addEventListener("click", function () { showOne(p, false); });
      grid.appendChild(open);
    });
    if (group.length === 1) showOne(at, true);
    var d = $("photos");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  }
  $("photo-back").addEventListener("click", function () {
    $("photo-one").hidden = true;
    $("photos-grid").hidden = false;
  });
  function drawPhotos() {
    photoLayer.clearLayers();
    $("photos-note").textContent = photos.length ? "" : "No photos from that time.";
    if (!$("photos-toggle").checked) return;
    var groups = {}, keys = [];
    photos.forEach(function (p) {
      var key = p.lat + "," + p.lon;
      if (!groups[key]) { groups[key] = []; keys.push(key); }
      groups[key].push(p);
    });
    keys.forEach(function (key) {
      var group = groups[key];
      var size = 36 + 4 * Math.min(group.length, 6);
      var label = group.length === 1 ? "1 photo" : group.length + " photos";
      var open = function () { showPhotos(group); };
      // A node, not a string: Leaflet would insert a string as HTML.
      var patch = L.marker([group[0].lat, group[0].lon], {
        icon: L.divIcon({ className: "photo-patch", html: el("span", "", String(group.length)), iconSize: [size, size] }),
        title: label
      }).on("click", open).on("keypress", function (e) {
        // Leaflet makes the patch a button for the keyboard, but Enter only opens a pop-up it knows.
        if (e.originalEvent.key === "Enter") open();
      }).addTo(photoLayer);
      patch.getElement().setAttribute("aria-label", label + ". Show them.");
    });
  }
  var photosAsked = 0;
  function loadPhotos() {
    var mine = ++photosAsked;
    getJSON("/api/public/photos?days=" + $("photos-range").value).then(function (list) {
      // A slower answer for a range chosen earlier.
      if (mine !== photosAsked) return;
      photos = list;
      $("photos-row").hidden = false;
      drawPhotos();
    }).catch(function () {
      // 404: this server shows no photos, and the row stays away.
    });
  }
  $("photos-toggle").addEventListener("change", drawPhotos);
  $("photos-range").addEventListener("change", loadPhotos);

  // ── Theme and about ────────────────────────────────────────────────────────
  $("theme").addEventListener("click", function () {
    var next = theme() === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("aurora-theme", next); } catch (e) {}
    drawAll(); drawOval();   // canvas colours follow the theme
    if (marker) marker.setStyle({ color: css("--text"), fillColor: css("--surface") });
  });
  $("about-open").addEventListener("click", function () {
    var d = $("about");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  });
  // A click on the dimmed page around a pop-up closes it. A click on the pop-up's
  // own padding also has the pop-up as its target, hence the edges.
  function closeOutside(e) {
    var r = this.getBoundingClientRect();
    if (e.target === this && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) this.close();
  }
  $("about").addEventListener("click", closeOutside);
  $("photos").addEventListener("click", closeOutside);

  // ── Start ──────────────────────────────────────────────────────────────────
  drawLegend();
  var m = /^#(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$/.exec(location.hash);
  if (m && Math.abs(+m[1]) <= 90 && Math.abs(+m[2]) <= 180) selectPoint(+m[1], +m[2], true);
  refresh();
  setInterval(refresh, REFRESH_MS);
  setInterval(showUpdated, 60 * 1000);
})();
