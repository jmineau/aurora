/* Aurora dashboard.  Plain JS + Leaflet from a CDN; no build step.
   Reads only /api/public/*, and through nav.js the signed-in member's own
   places.  All text goes in through textContent. */
(function () {
  "use strict";

  var REFRESH_MS = 5 * 60 * 1000;
  var SVG = "http://www.w3.org/2000/svg";

  // Map layers: each is one field of the grid, drawn with a ramp in five steps.
  // More = lighter, except darkness.
  var LAYERS = {
    score: {
      title: function (g) { return g && g.calibrated ? "Chance of seeing it now (%)" : "Visibility score now (0–100)"; },
      bins: [1, 10, 25, 50, 75], labels: ["1+", "10+", "25+", "50+", "75+"],
      note: "No colour: under 1 (daylight, cloud or no aurora).",
      value: function (g, i, j) { return g.score[i][j]; },
      colors: ["#46207a", "#8f2a85", "#d0475f", "#f58b3c", "#fbdc4e"]
    },
    overhead: {
      title: function () { return "Aurora overhead (OVATION %)"; },
      bins: [1, 10, 25, 50, 75], labels: ["1+", "10+", "25+", "50+", "75+"],
      note: "The oval: the chance of aurora straight up, before cloud, moon or daylight.",
      value: function () { return 0; },   // a picture, not cells: drawOval
      colors: [0.12, 0.35, 0.58, 0.73, 0.8].map(function (a) { return "rgba(74, 222, 128, " + a + ")"; })   // as in _oval_png
    },
    // The layer "overhead" with its switch on: these cells under the oval.
    aurora: {
      title: function () { return "Aurora overhead (green) and viewing area (blue), OVATION %"; },
      bins: [1, 10, 25, 50, 75], labels: ["1+", "10+", "25+", "50+", "75+"],
      note: "Blue is the best chance of aurora anywhere above the horizon, before cloud, moon or daylight. Outside the green it is low in the sky.",
      value: function (g, i, j) { return g.aurora[i][j]; },
      colors: ["#14306b", "#1f4a9e", "#3a70d1", "#74a2ee", "#bdd5fb"]   // not green: that is the oval
    },
    cloud: {
      title: function () { return "Cloud cover (%)"; },
      bins: [10, 30, 50, 70, 90], labels: ["10+", "30+", "50+", "70+", "90+"],
      note: "Environment Canada's 10 km weather model (RDPS), a new run every six hours. No colour: clear sky, or outside the model, which covers North America and the far north. The slider is in your time. The score uses another forecast, so the two can differ.",
      value: function (g, i, j) { return g.cloud[i][j]; },
      colors: ["#292929", "#575757", "#868686", "#bdbdbd", "#ebebeb"]
    },
    dark: {
      title: function () { return "Darkness (sun below the horizon)"; },
      bins: [0, 0.01, 0.34, 0.67, 1], labels: ["day", "dusk", "", "", "night"],
      note: "Full night is the sun 18° below the horizon.",
      value: function (g, i, j) { return g.dark[i][j]; },
      colors: ["#ddd5fb", "#a593e3", "#7560c2", "#4c3990", "#261a4d"]
    },
    bortle: {
      title: function () { return "Light pollution (Bortle 1–9)"; },
      bins: [3, 4, 5, 6, 7], labels: ["3+", "4+", "5+", "6+", "7+"],
      note: "No colour: dark sky (Bortle under 3). Sky glow modelled from night lights, about 10 km per pixel.",
      value: function (g, i, j) { return g.bortle[i][j]; },
      colors: ["#5a2a08", "#84400f", "#b35c18", "#e08a3c", "#fbc98f"]
    },
    moon: {
      title: function () { return "Moonlight (%)"; },
      bins: [1, 20, 40, 60, 80], labels: ["1+", "20+", "40+", "60+", "80+"],
      note: "No colour: the moon is down or new. Lit fraction of the moon, scaled by its height in the sky.",
      value: function (g, i, j) { return g.moon[i][j]; },
      colors: ["#4d3a05", "#75590a", "#a37e14", "#d4ac3a", "#f7dd8a"]
    },
    aod: {
      title: function () { return "Haze and smoke (aerosol optical depth)"; },
      bins: [0.1, 0.2, 0.4, 0.7, 1], labels: ["0.1+", "0.2+", "0.4+", "0.7+", "1+"],
      note: "No colour: clean air (under 0.1).",
      value: function (g, i, j) { return g.aod[i][j]; },
      colors: ["#40261c", "#613a2b", "#86553f", "#b3806a", "#e0bba9"]
    },
    elevation: {
      title: function () { return "Ground elevation (m)"; },
      bins: [250, 500, 1000, 1500, 2500], labels: ["250+", "500+", "1000+", "1500+", "2500+"],
      note: "No colour: under 250 m. Higher ground has less air to look through. About 10 km per pixel.",
      value: function (g, i, j) { return g.elevation[i][j]; },
      colors: ["#40341f", "#665433", "#92794e", "#c0a77c", "#f0e4c8"]
    },
    horizon: {
      title: function () { return "Terrain blocking the view toward the pole (°)"; },
      bins: [0.5, 1, 2, 4, 7], labels: ["0.5+", "1+", "2+", "4+", "7+"],
      note: "No colour: open horizon. Typical height of the terrain 2–20 km toward the pole, about 10 km per pixel; one valley or summit can differ a lot.",
      value: function (g, i, j) { return 0; },   // the coarse grid assumes a flat horizon
      colors: ["#4a1a3c", "#6e2a5a", "#96447e", "#c275a8", "#e8b5d6"]
    }
  };
  var FACTOR_LABELS = {
    daylight: "daylight", ovation: "little aurora in view", kp: "low geomagnetic activity",
    cloud: "cloud", aod: "haze or smoke", elev: "low elevation", moon: "moonlight",
    lp: "light pollution", pwv: "humidity", horiz: "terrain toward the pole"
  };

  var $ = function (id) { return document.getElementById(id); };
  var css = function (name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); };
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
  // The time at the place when its zone is given, else the device's.
  function clock(iso, zone) { return forecastTime(iso, zone, { hour: "2-digit", minute: "2-digit" }); }
  function ago(iso) {
    var m = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
    if (m < 1) return "just now";
    if (m < 60) return m + " min ago";
    return Math.round(m / 60) + " h ago";
  }

  // ── Map ────────────────────────────────────────────────────────────────────
  var map = L.map("map", { preferCanvas: true, worldCopyJump: true, minZoom: 2, zoomSnap: 0.5, zoomControl: false })
    .setView([52, -105], 3);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 10,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>, ' +
      '<a href="https://www.swpc.noaa.gov/products/aurora-30-minute-forecast">NOAA SWPC</a>, ' +
      '<a href="https://open-meteo.com/">Open-Meteo</a> (CC BY 4.0), <a href="https://github.com/opennight/opennight">source</a>'
  }).addTo(map);
  L.control.zoom({ position: "bottomright" }).addTo(map);

  // The cards lie over the map: what must stay in view goes in the part they
  // leave free.  On a phone they are one sheet: at the bottom, or on the left
  // when the phone is on its side.  On a wide screen the sheet has no size.
  function aside() { return $("sheet").offsetWidth > 0 && $("sheet").offsetWidth < $("map").offsetWidth; }
  function free() {
    var phone = $("sheet").offsetWidth > 0;
    return {
      paddingTopLeft: [aside() ? $("sheet").offsetWidth + 20 : phone || $("point").hidden ? 20 : 380, $("top").offsetHeight + 16],
      paddingBottomRight: [20, cover() + 20]
    };
  }
  // The height covered at the bottom.  The sheet scrolls, so the dock in it can be taller than what shows.
  function cover() { return aside() ? 0 : $("sheet").offsetHeight || $("dock").offsetHeight; }
  var resized = new ResizeObserver(function () {
    document.documentElement.style.setProperty("--cover", cover() + "px");
  });
  resized.observe($("sheet"));  // the phone's sheet; on a wide screen it has no box of its own
  resized.observe($("dock"));
  map.attributionControl.setPrefix(false);  // the credits fit on one line of a phone without it
  // A phone was turned: the open point stays in the part that is free now.
  map.on("resize", function () {
    if (state.point && !state.point.dragged) map.panInside([state.point.lat, state.point.lon], free());
  });

  var ovalLayer = L.layerGroup().addTo(map);
  var gridLayer = L.layerGroup().addTo(map);
  var nearLayer = L.layerGroup().addTo(map);
  var marker = null;
  var cloudLoaded = false;   // whether a tile of the chosen hour came
  var lpOverlay = null;      // a raster image, shown instead of cells on the layers that have one
  var state = { grid: null, oval: null, layer: "score", fitted: false, point: null, near: null, noRaster: {} };
  var LP_BOUNDS = [[-75, -180], [75, 180]];
  // Cloud comes as map tiles from Environment Canada, straight to the browser.
  var CLOUD_WMS = "https://geo.weather.gc.ca/geomet";
  var RASTERS = { cloud: CLOUD_WMS, bortle: "lightpollution.png", elevation: "elevation.png", horizon: "horizon.png" };
  var KM_PER_DEG = 111.195;

  // True when the current layer is drawn from a raster image.
  function rasterLayer() { return !!RASTERS[state.layer] && !state.noRaster[state.layer]; }

  // The whole UTC hour that many hours from now.
  function cloudHour() { return new Date(Math.floor(Date.now() / 3600000 + Number($("cloud-hour").value)) * 3600000); }
  function showCloudHour() {
    var k = Number($("cloud-hour").value);
    $("cloud-time").textContent = k ? cloudHour().toLocaleString([], { weekday: "short", hour: "numeric" }) : "Now";
    $("cloud-hour").style.setProperty("--at", k / $("cloud-hour").max * 100 + "%");
    $("cloud-hour").setAttribute("aria-valuetext", $("cloud-time").textContent);
  }
  function wmsTime() { return cloudHour().toISOString().slice(0, 19) + "Z"; }

  function drawCloud() {
    cloudLoaded = false;
    var tiles = lpOverlay = L.tileLayer.wms(CLOUD_WMS, {
      layers: "RDPS_10km_TotalCloudCover", styles: "CLOUD", pane: "overlayPane", format: "image/png", transparent: true, version: "1.3.0",
      time: wmsTime(), opacity: 0.75, maxZoom: 10, tileSize: 512,   // fewer requests, which the service counts
      attribution: 'Data Source: <a href="https://eccc-msc.github.io/open-data/en/licence/">Environment and Climate Change Canada</a>'
    });
    tiles.on("tileload", function () { cloudLoaded = true; });
    tiles.on("tileerror", function () {   // the service is down: fall back to the cells
      if (cloudLoaded || tiles !== lpOverlay) return;
      state.noRaster.cloud = true;
      drawAll();
      banner("The cloud map did not answer. Showing the cloud now, one value for each map cell.");
    });
    tiles.addTo(map);
  }

  function drawRaster() {
    if (lpOverlay) { lpOverlay.remove(); lpOverlay = null; }
    $("cloud-row").hidden = state.layer !== "cloud" || !rasterLayer();
    if (!rasterLayer()) return;
    var name = state.layer;
    if (name === "cloud") { showCloudHour(); drawCloud(); return; }
    // A light-pollution cell begins at a multiple of 0.1°; an elevation or
    // horizon cell is centred on one, so its picture starts half a cell west.
    lpOverlay = L.imageOverlay("/api/public/" + RASTERS[name],
      name === "bortle" ? LP_BOUNDS : [[-75, -180.05], [75, 179.95]],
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
    var south = Math.min.apply(null, lats), north = Math.max.apply(null, lats);
    var hl = n.spacing_km / KM_PER_DEG / 2, hw = hl / Math.cos((south + north) * Math.PI / 360);   // to the cells' edges
    return L.latLngBounds([south - hl, Math.min.apply(null, lons) - hw],
                          [north + hl, Math.max.apply(null, lons) + hw]);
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
    // Not over the cloud picture: their cloud is another forecast's, and for now.
    if (state.layer !== "cloud" || !rasterLayer()) n.sites.forEach(function (s) {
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

  function drawAll() { drawLegend(); drawRaster(); drawGrid(); drawOval(); drawNear(); }

  function rampColor(layer, value) {
    var step = 0;
    for (var i = 0; i < layer.bins.length; i++) if (value >= layer.bins[i]) step = i + 1;
    return step ? layer.colors[step - 1] : null;
  }

  function cellWhy(dark, aurora, cloud) {
    if (dark <= 0) return "Daylight";
    if (aurora < 1) return "No aurora in view";
    if (cloud >= 80) return "Cloudy";
    return dark < 1 ? "Twilight" : "";
  }

  // The row or column of a grid that a latitude or longitude falls in.
  function cellIndex(axis, step, value) {
    return Math.max(0, Math.min(axis.length - 1, Math.round((value - axis[0]) / step)));
  }

  // d holds the score, aurora and cloud: the fine grid, or g itself where there is none.
  function cellTip(g, d, at) {
    var i = cellIndex(g.lats, g.lat_step, at.lat), j = cellIndex(g.lons, g.lon_step, at.lng);
    var m = cellIndex(d.lats, d.lat_step, at.lat), n = cellIndex(d.lons, d.lon_step, at.lng);
    var box = el("div");
    var head = el("div");
    head.appendChild(el("b", null, String(d.score[m][n])));
    head.appendChild(document.createTextNode(g.calibrated ? "% chance" : " / 100"));
    var why = cellWhy(g.dark[i][j], d.aurora[m][n], d.cloud[m][n]);
    if (why) head.appendChild(document.createTextNode(" · " + why));
    box.appendChild(head);
    box.appendChild(el("div", null, "Aurora in view " + d.aurora[m][n] + "% · cloud " + d.cloud[m][n] + "%"));
    box.appendChild(el("div", null, coord(d.lats[m], d.lons[n]) + " · click for a full check"));
    return box;
  }

  // Clamped like Leaflet's own projection, which has no poles.
  function mercator(lat) {
    lat = Math.max(-85.0511287798, Math.min(85.0511287798, lat));
    return Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360));
  }

  function cellBounds(d) {
    var hl = d.lat_step / 2, hw = d.lon_step / 2;
    return [[d.lats[0] - hl, d.lons[0] - hw], [d.lats[d.lats.length - 1] + hl, d.lons[d.lons.length - 1] + hw]];
  }

  // The cells of a layer as one picture: tens of thousands are too many shapes for a phone.
  function drawCells(d, layer) {
    var b = cellBounds(d), top = mercator(b[1][0]), high = top - mercator(b[0][0]), wide = b[1][1] - b[0][1];
    var size = Math.max(4, Math.round(1600 / d.lons.length));   // pixels across a cell
    var canvas = document.createElement("canvas"), ctx = canvas.getContext("2d");
    canvas.width = size * d.lons.length;
    canvas.height = Math.round(canvas.width * high / (wide * Math.PI / 180));   // square Mercator pixels
    function y(lat) { return Math.round((top - mercator(lat)) / high * canvas.height); }
    function x(lon) { return Math.round((lon - b[0][1]) / wide * canvas.width); }
    d.lats.forEach(function (lat, i) {
      var from = y(lat + d.lat_step / 2), to = y(lat - d.lat_step / 2);
      d.lons.forEach(function (lon, j) {
        var color = rampColor(layer, layer.value(d, i, j));
        if (!color) return;
        ctx.fillStyle = color;
        ctx.fillRect(j * size, from, size, to - from);
      });
    });
    var near = nearBounds();   // "best spots" draws its own cells there
    if (near) {
      ctx.clearRect(x(near.getWest()), y(near.getNorth()),
        x(near.getEast()) - x(near.getWest()), y(near.getSouth()) - y(near.getNorth()));
    }
    L.imageOverlay(canvas.toDataURL(), b, { opacity: 0.72, interactive: false, className: "raster" }).addTo(gridLayer);
  }

  function drawGrid() {
    var g = state.grid, layer = LAYERS[state.layer];
    gridLayer.clearLayers();
    if (!g) return;
    var d = g.fine || g;   // the fine grid has the score, the aurora and the cloud
    if (!rasterLayer()) drawCells(g.fine && g.fine[state.layer] ? g.fine : g, layer);
    // One clear rectangle over the whole grid says what is under the pointer, coloured or
    // not, also where "best spots" leaves a gap.  Over the cloud picture, a cell's own
    // cloud would contradict what is drawn.
    if (state.layer !== "cloud" || !rasterLayer()) {
      var hit = L.rectangle(cellBounds(d), { stroke: false, fillOpacity: 0 });
      hit.bindTooltip("", { sticky: true, className: "cell-tip", direction: "top" });
      hit.on("mouseover mousemove", function (e) { hit.setTooltipContent(cellTip(g, d, e.latlng)); });
      hit.addTo(gridLayer).bringToBack();   // the cells of "best spots" come first
    }
    if (!state.fitted) {
      state.fitted = true;
      map.fitBounds(cellBounds(g), free());
    }
  }

  function drawOval() {
    ovalLayer.clearLayers();
    if (!state.oval || $("layer").value !== "overhead") return;
    [-360, 0, 360].forEach(function (east) {   // and in the worlds beside, or it would end at 180°
      // Over the cells, also those of "best spots": Leaflet puts their canvas at 100.
      L.imageOverlay(state.oval.src, [[-85, east - 180], [85, east + 180]], { zIndex: 150, interactive: false }).addTo(ovalLayer);
    });
  }

  // Loaded before it is drawn, so that the last oval stays when the server has none.
  // The picture itself is kept: the browser soon forgets one that is not on the page.
  function loadOval() {
    return new Promise(function (done, failed) {
      // A page reuses a picture it has already shown, however old, unless the address differs.
      var url = "/api/public/oval.png?" + Math.floor(Date.now() / 300000), img = new Image();
      img.onload = function () { done(img); };
      img.onerror = function () { failed(new Error("OVATION data is unavailable right now.")); };
      img.src = url;
    });
  }

  function drawLegend() {
    var layer = LAYERS[state.layer], ramp = $("ramp");
    $("legend-title").textContent = ramp.title = layer.title(state.grid);
    $("legend-note").textContent = state.layer === "cloud" && !rasterLayer()
      ? "The cloud map did not answer. Shown instead: the forecast the score uses, one value for each map cell." : layer.note;
    ramp.textContent = "";
    if (state.layer === "aurora") LAYERS.overhead.colors.forEach(function (c) {   // a strip of its own over the blue one
      ramp.appendChild(el("i")).style.background = c;
    });
    for (var i = 0; i < 5; i++) {
      var d = el("div");
      var sw = el("i");
      sw.style.background = layer.colors[i];
      d.appendChild(sw);
      d.appendChild(document.createTextNode(layer.labels[i] || " "));
      ramp.appendChild(d);
    }
  }

  function pickLayer() {
    var overhead = $("layer").value === "overhead";
    $("in-view-row").hidden = !overhead;
    state.layer = overhead && $("in-view").checked ? "aurora" : $("layer").value;
    state.noRaster.cloud = false;   // it may be back
    drawAll();
  }
  $("layer").addEventListener("change", pickLayer);
  $("in-view").addEventListener("change", pickLayer);
  var cloudTimer = null;
  $("cloud-hour").addEventListener("input", function () {
    showCloudHour();
    clearTimeout(cloudTimer);       // tiles only where the slider rests
    cloudTimer = setTimeout(function () {
      if (state.layer !== "cloud" || !lpOverlay) return;
      cloudLoaded = false;          // an hour that does not load must not look like a clear one
      lpOverlay.setParams({ time: wmsTime() });
    }, 200);
  });

  // ── Conditions ─────────────────────────────────────────────────────────────────
  function showConditions(c) {
    $("kp").textContent = c.kp.value.toFixed(1);
    $("kp-level").textContent = c.kp.level;
    $("kp-scale").querySelectorAll("dt").forEach(function (dt) {   // "3–4": the row that Kp now is in
      var ends = dt.textContent.split("–"), kp = Math.floor(c.kp.value), here = kp >= ends[0] && kp <= ends[ends.length - 1];
      dt.classList.toggle("here", here);
      if (here) dt.setAttribute("aria-current", "true"); else dt.removeAttribute("aria-current");
    });
    var edge = c.ovation.north_edge_lat;
    $("edge").textContent = edge === null ? "–" : Math.round(edge) + "°N";
    $("about-model").textContent = c.calibration.active
      ? "It is fitted to " + c.calibration.n_samples + " reports, so 40 means a 40% chance."
      : "It is not fitted to sightings yet: read it as a ranking from 0 to 100, not as a percent.";
  }

  function showUpdated() {
    var g = state.grid;
    if (!g) return;
    $("updated").textContent = "Updated " + ago(g.computed_at) + (g.stale ? " · stale" : "");
    $("updated").title = "Grid computed " + new Date(g.computed_at).toLocaleString() +
      "; OVATION forecast for " + new Date(g.forecast_time).toLocaleString() +
      "; cloud forecast fetched " + new Date(g.weather_at).toLocaleString();
  }

  function banner(text, isError) {
    var b = $("banner");
    b.hidden = !text;
    b.textContent = text || "";
    b.className = "banner float" + (isError ? " error" : "");
  }

  // ── Kp chart ───────────────────────────────────────────────────────────────
  function drawKp(o) {
    var box = $("kp-chart");
    box.textContent = "";
    var steps = o.steps;
    if (!steps.length) { box.appendChild(el("p", "hint", "No Kp data.")); return; }
    // Drawn at the width it has, so its text keeps its size.
    var W = Math.max(box.clientWidth, 150), H = 114, L0 = 18, R0 = 4, T0 = 30, B0 = 18;
    var pw = W - L0 - R0, ph = H - T0 - B0, bw = pw / steps.length;
    var y = function (kp) { return T0 + ph - Math.min(kp, 9) / 9 * ph; };
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Bar chart of 3-hourly planetary Kp: the last three days observed and NOAA's forecast" });
    var title = svg("text", { x: 0, y: 11, "class": "title" });
    title.textContent = "Kp: last 3 days and forecast";
    root.appendChild(title);
    [0, 3, 6, 9].forEach(function (k) {
      root.appendChild(svg("line", { x1: L0, x2: W - R0, y1: y(k), y2: y(k), "class": "grid" }));
      var t = svg("text", { x: L0 - 4, y: y(k) + 3, "text-anchor": "end" });
      t.textContent = k;
      root.appendChild(t);
    });
    root.appendChild(svg("line", { x1: L0, x2: W - R0, y1: y(5), y2: y(5), "class": "storm" }));
    var storm = svg("text", { x: W - R0, y: y(5) - 3, "text-anchor": "end" });
    storm.textContent = "storm";
    root.appendChild(storm);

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
      // By the clock too: NOAA calls the current UTC day "estimated", its hours to come as well.
      var predicted = s.kind === "predicted" || t0 > new Date(o.now);
      var h = Math.max(T0 + ph - y(s.kp), 1);
      var bar = svg("rect", { x: x + 1, y: T0 + ph - h, width: Math.max(bw - 2, 1), height: h, rx: 1,
        "class": "bar" + (predicted ? " predicted" : "") });
      // Hit target is the full column, wider and taller than the bar.
      var hit = svg("rect", { x: x, y: T0, width: bw, height: ph, "class": "hit" });
      var show = function () {
        tip.textContent = "Kp " + s.kp.toFixed(1) + " · " + (predicted ? "forecast" : s.kind) + " · " +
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

  $("kp-about-open").addEventListener("click", function () {
    var d = $("kp-about");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  });
  $("kp-about").addEventListener("click", closeOutside);

  // The 27-day outlook: one Kp a day, asked for when it is opened.
  $("kp-days-open").addEventListener("click", function () {
    var d = $("kp-days"), list = $("kp-days-list");
    list.textContent = "Loading…";
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
    getJSON("/api/public/kp-27-day").then(function (o) {
      list.textContent = "";
      o.days.forEach(function (day) {
        // A UTC date, not a moment: shown as it is, in any time zone.
        list.appendChild(el("dt", null, new Date(day.date + "T00:00Z").toLocaleDateString([],
          { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" })));
        var m = el("div", "meter"), bar = el("i");
        bar.style.width = Math.round(day.kp / 9 * 100) + "%";
        m.appendChild(bar);
        list.appendChild(m);
        list.appendChild(el("dd", null, "Kp " + day.kp));
      });
      $("kp-days-issued").textContent = "Issued by NOAA " + new Date(o.issued).toLocaleDateString() + ".";
    }).catch(function (err) { list.textContent = err.message; });
  });
  $("kp-days").addEventListener("click", closeOutside);

  // ── Solar wind ─────────────────────────────────────────────────────────────
  // The words' limits are rules of thumb, not NOAA's.  Nothing is scored by them.
  function above(v, limits, words) {   // the word of the last limit v reaches
    return words[limits.filter(function (l) { return v >= l; }).length];
  }
  var WIND = [
    { key: "bz", name: "North–south field (Bz)", unit: "nT", lo: -10, hi: 10, digits: 1,
      about: "The one to watch. The farther below zero, and the longer it stays there, the better. Hours at −10 or lower can start a storm.",
      word: function (v) { return above(v, [-10, -5, -1, 1], ["strongly south", "south", "slightly south", "near zero", "north"]); } },
    { key: "speed", name: "Speed", unit: "km/s", lo: 0, hi: 800, digits: 0,
      about: "Faster is better. About 400 is usual; fast streams run from 500 to 800.",
      word: function (v) { return above(v, [350, 500, 700], ["slow", "typical", "fast", "very fast"]); } },
    { key: "density", name: "Density", unit: "per cm³", lo: 0, hi: 10, digits: 0,
      about: "Denser pushes harder on Earth's field. It matters less than the field and the speed.",
      word: function (v) { return above(v, [3, 10], ["thin", "typical", "dense"]); } },
    { key: "power", also: "power_south", name: "Aurora power", unit: "GW", lo: 0, hi: 60, digits: 0,
      about: "The result: NOAA's estimate of the energy going into the whole aurora around each pole. Higher is brighter and wider.",
      word: function (v) { return above(v, [20, 50, 100], ["low", "moderate", "high", "very high"]); } }
  ];
  // The word for the field: what it means, in the pop-up and under the number in the bar.
  var FEEDS = {
    "strongly south": ["The field points strongly south, which feeds the aurora a lot.", "helps a lot"],
    "south": ["The field points south, which feeds the aurora.", "helps aurora"],
    "slightly south": ["The field points slightly south, which feeds the aurora a little.", "helps a little"],
    "near zero": ["The field points neither way, so less feeds the aurora.", "not helping"],
    "north": ["The field points north, so less feeds the aurora.", "not helping"]
  };

  function signed(q, v) {
    var t = Math.abs(v).toFixed(q.digits);
    return q.key !== "bz" || Number(t) === 0 ? t : (v < 0 ? "−" : "+") + t;
  }

  function clearWind(message) {
    state.wind = null;
    $("bz").textContent = "–";
    $("bz-note").textContent = "";
    $("wind-now").textContent = message;
    $("wind-charts").hidden = true;
    $("wind-travel").textContent = "";
  }

  function showWind(w) {
    state.wind = w.steps;
    var last = w.steps[w.steps.length - 1], word = WIND[0].word(last.bz);
    $("bz").textContent = "Bz " + signed(WIND[0], last.bz);
    $("bz-note").textContent = FEEDS[word][1];
    var hours = Math.round(w.steps.filter(function (s) { return s.bz !== null && s.bz <= -1; }).length / 12);
    var said = "Now: " + FEEDS[word][0].replace("The", "the") + " It can turn within minutes." +
      (hours ? " It pointed south for about " + hours + " of the last 6 hours." : "");
    if ($("wind-now").textContent !== said) $("wind-now").textContent = said;   // read aloud on a change
    // 1.5 million km at the wind's speed, to 5 minutes.
    $("wind-travel").textContent = "Measured 1.5 million km toward the sun" + (last.speed
      ? ", about " + Math.round(1.5e6 / last.speed / 300) * 5 + " minutes before it gets here." : ".");
    $("wind-charts").hidden = false;
    if ($("wind").open) drawWind();
  }

  function drawWind() {
    var box = $("wind-charts");
    box.textContent = "";
    if (!state.wind) return;
    WIND.forEach(function (q, i) {
      var row = el("div"), stat = el("div", "stat"), chart = el("div", "chart");
      var known = state.wind.filter(function (s) { return s[q.key] !== null; });
      var end = known[known.length - 1], now = state.wind[state.wind.length - 1];
      // A value from half an hour ago is not "now": the row then has its line and no number.
      var fresh = end && new Date(now.time) - new Date(end.time) <= 15 * 60 * 1000;
      var value = el("span", "stat-value " + q.key, fresh ? signed(q, end[q.key]) + " " : "– ");
      value.appendChild(el("small", null, q.unit + (q.key === "power" ? " north" : "")));
      stat.appendChild(el("span", "stat-label", q.name));
      stat.appendChild(value);
      if (q.also) {   // the numbers have the colours of their lines
        var south = el("span", "stat-value " + q.also, (fresh && end[q.also] !== null ? signed(q, end[q.also]) : "–") + " ");
        south.appendChild(el("small", null, q.unit + " south"));
        stat.appendChild(south);
      }
      stat.appendChild(el("span", "stat-note", fresh ? q.word(q.also ? Math.max(end[q.key], end[q.also]) : end[q.key]) : "no data"));
      row.appendChild(stat);
      row.appendChild(chart);
      if (q.key === "bz") {
        var key = el("p", "wind-key");
        key.appendChild(el("span", "swatch oval"));
        key.appendChild(document.createTextNode(" Field pointing south"));
        row.appendChild(key);
      }
      row.appendChild(el("p", "fine", q.about));
      box.appendChild(row);
      windChart(chart, q, known, i === WIND.length - 1);
    });
  }

  function windChart(box, q, known, hours) {
    var values = known.map(function (s) { return s[q.key]; });
    if (q.also) values = values.concat(known.map(function (s) { return s[q.also]; }).filter(function (v) { return v !== null; }));
    // The scale is fixed, so a quiet night looks quiet; it doubles until a storm fits.
    var lo = q.lo, hi = q.hi;
    while (values.some(function (v) { return v > hi || (lo < 0 && v < lo); })) { lo *= 2; hi *= 2; }
    var W = Math.max(box.clientWidth, 120), h = q.key === "bz" || q.also ? 70 : 40, L = 30, R = 6, T = 7;
    var H = T + h + (hours ? 20 : 7), pw = W - L - R;
    var steps = state.wind, t0 = new Date(steps[0].time).getTime(), span = new Date(steps[steps.length - 1].time) - t0 || 1;
    var x = function (time) { return L + (new Date(time) - t0) / span * pw; };
    var y = function (v) { return T + (hi - v) / (hi - lo) * h; };
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": q.name + (q.also ? ", north and south" : "") + ", last 6 hours" +
      (values.length ? ": from " + signed(q, Math.min.apply(null, values)) + " to " + signed(q, Math.max.apply(null, values)) + " " + q.unit : ": no data") });
    [lo, (lo + hi) / 2, hi].forEach(function (v) {
      root.appendChild(svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), "class": q.key === "bz" && v === 0 ? "zero" : "grid" }));
      var t = svg("text", { x: L - 4, y: y(v) + 3, "text-anchor": "end" });
      t.textContent = signed(q, v).replace(/\.0$/, "");
      root.appendChild(t);
    });
    // A gap in the data is a gap in the line.
    var south = "", trace = function (key) {
      var d = "", before = null;
      known.forEach(function (s) {
        if (s[key] === null) return;
        var a = x(s.time).toFixed(1), joined = before && new Date(s.time) - new Date(before.time) <= 10 * 60 * 1000;
        // "h0": a value alone between two gaps is a dot.
        d += (joined ? "L" : "M") + a + " " + y(s[key]).toFixed(1) + (joined ? "" : "h0");
        if (key === "bz" && joined) {
          south += "M" + x(before.time).toFixed(1) + " " + y(0) + "V" + y(Math.min(before.bz, 0)).toFixed(1) +
            "L" + a + " " + y(Math.min(s.bz, 0)).toFixed(1) + "V" + y(0) + "Z";
        }
        before = s;
      });
      return d;
    };
    var line = trace(q.key);
    if (south) root.appendChild(svg("path", { d: south, "class": "south" }));
    root.appendChild(svg("path", { d: line, "class": "line " + q.key }));
    if (q.also) root.appendChild(svg("path", { d: trace(q.also), "class": "line " + q.also }));
    if (hours) {
      var each = pw < 280 ? 2 : 1, hour = new Date(t0);
      for (hour.setMinutes(60, 0, 0); x(hour) < W - R - 45; hour.setHours(hour.getHours() + each)) {
        var lab = svg("text", { x: x(hour), y: H - 4, "text-anchor": "middle" });
        lab.textContent = hour.toLocaleTimeString([], { hour: "numeric" });
        root.appendChild(lab);
      }
      var end = svg("text", { x: W - R, y: H - 4, "text-anchor": "end" });
      end.textContent = "now";
      root.appendChild(end);
    }
    var tip = el("div", "chart-tip"), mark = svg("line", { y1: T, y2: T + h, "class": "now", visibility: "hidden" });
    tip.hidden = true;
    root.appendChild(mark);
    var show = function (e) {
      var r = root.getBoundingClientRect(), at = (e.clientX - r.left) / r.width * W;
      var s = known.reduce(function (a, b) { return Math.abs(x(b.time) - at) < Math.abs(x(a.time) - at) ? b : a; });
      tip.textContent = signed(q, s[q.key]) + (q.also && s[q.also] !== null ? " north, " + signed(q, s[q.also]) + " south" : "") + " " + q.unit + " · " +
        new Date(s.time).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      tip.style.top = T / H * 100 + "%";
      mark.setAttribute("x1", x(s.time)); mark.setAttribute("x2", x(s.time));
      mark.setAttribute("visibility", "visible");
      tip.hidden = false;
      // Kept inside the pop-up, which cuts off what sticks out.
      tip.style.left = "0";   // at the right edge it would wrap, and measure too narrow
      var half = tip.offsetWidth / 2;
      tip.style.left = Math.min(Math.max(x(s.time), half), W - half) / W * 100 + "%";
    };
    var hit = svg("rect", { x: L, y: 0, width: pw, height: T + h, "class": "hit" });
    if (known.length) {
      hit.addEventListener("pointermove", show);
      hit.addEventListener("pointerdown", show);
      hit.addEventListener("pointerleave", function (e) {
        if (e.pointerType === "touch") return;   // the finger lifts to read it
        tip.hidden = true;
        mark.setAttribute("visibility", "hidden");
      });
    }
    root.appendChild(hit);
    box.appendChild(root);
    box.appendChild(tip);
  }

  function openWind() {
    var d = $("wind");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
    drawWind();   // now that it has a width
  }
  $("wind-open").addEventListener("click", openWind);
  $("wind-about-open").addEventListener("click", openWind);
  $("wind").addEventListener("click", closeOutside);

  // ── NOAA's storm watch ─────────────────────────────────────────────────────
  var STORMS = ["", "minor", "moderate", "strong", "severe", "extreme"];

  // *steps*: the Kp outlook, or null when it did not load.
  function showStorm(watch, steps) {
    var box = $("storm"), now = Date.now();
    box.hidden = !watch;
    if (!watch) { box.textContent = ""; return; }
    var from = new Date(watch.start), to = new Date(watch.end);
    // NOAA's days are UTC days; here they are told in the reader's time.
    var when = function (t) {
      return t.toLocaleString([], { weekday: "long", hour: "numeric", minute: "2-digit" });
    };
    var icon = svg("svg", { viewBox: "0 0 16 16", width: 16, height: 16, fill: "none", "stroke-width": 1.8,
      "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" });
    icon.appendChild(svg("path", { d: "M8 2 15 14H1ZM8 7v3M8 12v.01" }));
    var text = el("span");
    // The level is the highest of the days: the others may have less.
    var most = watch.level > 1 && to - from > 24 * 3600 * 1000 ? "up to " : "";
    text.appendChild(el("b", null, "Storm watch, " + most + STORMS[watch.level] + " (G" + watch.level + ")"));
    text.appendChild(document.createTextNode((from > now ? " from " + when(from) : "") + " until " + when(to) + "."));
    var best = (steps || []).filter(function (s) {
      var t = new Date(s.time);
      return s.kind !== "observed" && s.kp >= 4.5 && t.getTime() + 3 * 3600 * 1000 > now && t >= from && t < to;
    }).reduce(function (a, b) { return a && a.kp >= b.kp ? a : b; }, null);
    if (best) {
      text.appendChild(document.createTextNode(" Strongest in the 3 hours from " + when(new Date(best.time)) +
        ": Kp " + Math.round(best.kp) + "."));
    }
    if (box.textContent === text.textContent) return;   // a screen reader would say it again
    box.textContent = "";
    box.appendChild(icon);
    box.appendChild(text);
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
  function again() { clearTimeout(retryTimer); retryTimer = setTimeout(refresh, 15 * 1000); }

  function refresh() {
    loadPhotos();   // on its own: a server without photos is no problem to report
    var problems = [];
    var note = function (what) { return function (e) { problems.push(what + ": " + e.message); }; };
    var outlook = getJSON("/api/public/kp-outlook");
    return Promise.all([
      getJSON("/api/public/conditions").then(showConditions).catch(note("Conditions")),
      getJSON("/api/public/grid").then(function (g) {
        state.grid = g;
        state.noRaster.cloud = false;   // it may be back
        dropOldNear();
        drawAll(); showUpdated();
      }).catch(note("Map")),
      loadOval().then(function (img) { state.oval = img; drawOval(); }).catch(note("Oval")),
      outlook.then(drawKp).catch(function (e) {
        $("kp-chart").textContent = "";
        $("kp-chart").appendChild(el("p", "hint", e.message));
      }),
      getJSON("/api/public/solar-wind").then(showWind).catch(function (e) { clearWind(e.message); }),
      // Without an answer the last notice stays as it is.
      Promise.all([getJSON("/api/public/storm-watch"), outlook.catch(function () { return { steps: null }; })])
        .then(function (a) { showStorm(a[0].watch, a[1].steps); }).catch(function () {})
    ]).then(function () {
      if (problems.length) {
        banner(problems[0], true);
        if (!state.grid) {
          again();   // the first visit after a restart: the server is still building it
          $("updated").textContent = "No data";
        }
      } else {
        var g = state.grid;
        if (g && g.updating) again();
        banner(g && g.stale ? "Some live data is unavailable; the map may be out of date."
          : g && g.updating ? "Updating the map…" : "");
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
    $("point").hidden = false;
    var body = $("readout-body");
    body.textContent = "";
    body.appendChild(el("p", "hint", text));
  }

  function showPoint(p, label) {
    var body = $("readout-body");
    body.textContent = "";
    var score = el("div", "score", String(Math.round(p.visibility_score)));
    score.appendChild(el("small", null, p.calibrated ? "% chance" : " / 100"));
    body.appendChild(score);
    var f = p.factors;
    body.appendChild(el("div", "why",
      p.visibility_score >= 50 ? "Good odds right now. Look toward the " + (p.aurora_equatorward ? "equator." : "pole.")
        : "Held back most by " + (FACTOR_LABELS[p.limiting_factor] || p.limiting_factor) + "."));
    body.appendChild(el("p", "fine", "Checked at " + clock(p.checked_at, p.timezone) + ", " + coord(p.lat, p.lon)));
    var night = el("div", "tonight");
    night.appendChild(el("p", "hint", "Loading tonight…"));
    body.appendChild(night);
    loadTonight(p, night);
    var dl = el("dl", "factors");
    row(dl, "Darkness", f.dark >= 1 ? "night" : f.dark <= 0 ? "day" : "twilight", f.dark);
    row(dl, "Aurora in view", Math.round(p.ovation_probability) + "%" +
      (p.aurora_elevation_deg !== null ? " at " + Math.round(p.aurora_elevation_deg) + "° up" : ""), f.ovation);
    row(dl, "Kp", p.kp_index.toFixed(1), f.kp);
    // Toward the equator the score uses the cloud overhead, not the poleward sample.
    row(dl, "Cloud", Math.round(p.cloud_cover_pct) + "%" +
      (p.aurora_equatorward ? "" : " / " + Math.round(p.cloud_poleward_pct) + "% poleward"), f.cloud);
    row(dl, "Moonlight", Math.round(p.moon_effective * 100) + "%", f.moon);
    row(dl, "Light pollution", "Bortle " + Math.round(p.bortle), f.lp);
    row(dl, "Haze (AOD)", p.aod_550nm.toFixed(2), f.aod);
    row(dl, "Terrain", Math.round(p.horizon_deg) + "° horizon", f.horiz);
    row(dl, "Elevation", Math.round(p.elevation_m) + " m", f.elev);
    body.appendChild(dl);
    if (p.cameras && p.cameras.length) {   // an answer kept from before an update has none
      body.appendChild(el("h3", "sec cameras", "Live sky cameras"));
      p.cameras.forEach(function (c) {
        var a = el("a", "camera", "Camera: " + c.name);
        a.href = c.url;
        a.target = "_blank";
        a.rel = "noopener";
        a.appendChild(el("span", null, c.km.toLocaleString() + " km away, dark there"));
        body.appendChild(a);
      });
      body.appendChild(el("p", "fine", "Aurora over a camera far away may not be in sight from here. " +
        "The cameras belong to others, and may be off or clouded over."));
    }
    var actions = el("div", "actions");
    var share = el("button", "btn", "Copy link");
    share.type = "button";
    share.addEventListener("click", function () {
      history.replaceState(null, "", "#" + p.lat + "," + p.lon);  // not there yet for a member's own place
      var done = function (ok) { share.textContent = ok ? "Link copied" : "Copy the address bar"; };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(location.href).then(function () { done(true); }, function () { done(false); });
      } else { done(false); }
    });
    var how = el("button", "linklike", "How is this scored?");
    how.type = "button";
    how.addEventListener("click", openAbout);
    var near = el("button", "btn", "Best spots within 3 h");
    near.type = "button";
    near.addEventListener("click", function () { loadNear(p.lat, p.lon, label); });
    actions.appendChild(near);
    actions.appendChild(share);
    actions.appendChild(how);
    body.appendChild(actions);
  }

  // ── Tonight: hourly outlook for the coming night ───────────────────────────
  function showTonight(t, box) {
    box.textContent = "";
    box.appendChild(el("h3", "sec", "Tonight"));
    if (!t.hours.length) {
      box.appendChild(el("p", "hint", "The sun does not set here in the next 24 hours."));
      return;
    }
    box.appendChild(el("p", "why", t.best
      ? "Best around " + hourText(t.best, t.timezone) + "."
      : "No hour scores above 1 tonight."));
    var top = Math.max.apply(null, t.hours.map(function (h) { return h.score; }));
    var chart = el("ol", "night"), long = t.hours.length > 16;   // no room for "100" in each box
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
      var cloud = el("em", null, long ? "\u00a0" : String(h.cloud));
      cloud.style.background = "rgba(255, 255, 255, " + (0.04 + h.cloud / 400) + ")";   // dimmer than the score
      li.appendChild(cloud);
      chart.appendChild(li);
    });
    box.appendChild(el("p", "fine", t.calibrated ? "Chance to see it, %" : "Score out of 100"));
    box.appendChild(chart);
    box.appendChild(el("p", "fine", "Cloud cover" + (long ? ", lighter is more" : ", %")));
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
    $("near-title").textContent = "Best within 3 h of " + (origin || coord(n.lat, n.lon)) +
      ", scored at " + clock(n.computed_at, n.timezone);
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

  // The area is scored once: a search draws on a small budget of the whole server, so the
  // page does not ask again by itself.  Its cells leave a map that has moved on since.
  var NEAR_MAX_MS = 30 * 60 * 1000;
  function dropOldNear() {
    var n = state.near;
    if (!n || Date.now() - new Date(n.computed_at).getTime() < NEAR_MAX_MS) return;
    state.near = null;
    $("near").textContent = "";
    $("near").appendChild(el("li", "hint",
      "Too old to show with the map as it is now. Press \"Best spots within 3 h\" to score the area again."));
  }

  function loadNear(lat, lon, origin) {
    var token = state.point;
    // The answer before goes now, or a new map could call it too old in place of the line below.
    state.near = null;
    drawGrid(); drawNear();
    $("near-sec").hidden = false;
    $("near-title").textContent = "Best within 3 h";
    $("near").textContent = "";
    $("near").appendChild(el("li", "hint", "Scoring the area around " + coord(lat, lon) + "…"));
    $("near-sec").scrollIntoView({ behavior: "smooth", block: "nearest" });
    getJSON("/api/public/nearby?lat=" + lat + "&lon=" + lon).then(function (n) {
      if (state.point !== token) { showNear(); return; }  // closed, or another point by now
      state.near = n;
      drawGrid(); drawNear(); showNear(origin);
      $("near-sec").scrollIntoView({ behavior: "smooth", block: "nearest" });
      var b = nearBounds();
      if (b) map.fitBounds(b.pad(0.1), free());
    }).catch(function (err) {
      if (state.point !== token) { showNear(); return; }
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
    lastPlace.forget();
    $("point").hidden = true;
    $("map").focus();
  }
  $("point-close").addEventListener("click", clearPoint);

  // `home` is the signed-in member's own place, shown without being asked: it
  // stays out of the address bar, which people copy.
  var choice = 0;   // counts the places asked for: a slow lookup must not replace a newer one
  function selectPoint(lat, lon, pan, label, home) {
    choice++;
    searchMsg("");
    lat = Math.round(lat * 10) / 10;
    lon = Math.round((((lon + 180) % 360 + 360) % 360 - 180) * 10) / 10;
    state.point = { lat: lat, lon: lon };
    if (marker) marker.remove();
    marker = L.circleMarker([lat, lon], { radius: 7, weight: 2, color: css("--text"), fillColor: css("--surface"), fillOpacity: 1, interactive: false }).addTo(map);
    $("point-title").textContent = label || coord(lat, lon);
    showMessage("Checking…");
    $("sheet").scrollTop = $("point").scrollTop = 0;
    if (!home) state.fitted = true;  // or the first grid would zoom back out
    if (pan) map.fitBounds([[lat, lon], [lat, lon]], Object.assign({ maxZoom: Math.max(map.getZoom(), 5) }, free()));
    if (!home) {
      history.replaceState(null, "", "#" + lat + "," + lon);
      lastPlace.set(lat, lon, label);
    }
    var token = state.point;
    getJSON("/api/public/point?lat=" + lat + "&lon=" + lon).then(function (p) {
      if (state.point !== token) return;
      showPoint(p, label);
      // From under the card, now at its size, unless the map was dragged since.
      if (!token.dragged) map.panInside([lat, lon], free());
    }).catch(function (err) {
      if (state.point !== token) return;
      showMessage(err.status === 429 ? busy("The point check", err) : "Could not check this point: " + err.message);
    });
  }

  map.on("dragstart", function () { if (state.point) state.point.dragged = true; });
  map.on("click", function (e) { var ll = e.latlng.wrap(); selectPoint(ll.lat, ll.lng, false); });

  // ── Search and location ────────────────────────────────────────────────────
  function searchMsg(text) { $("search-msg").textContent = text || ""; }
  // It hangs over the card and its X: the next press anywhere takes it away.
  document.addEventListener("pointerdown", function () { searchMsg(""); });

  $("search").addEventListener("submit", function (e) {
    e.preventDefault();
    var q = $("q").value.trim();
    if (q.length < 2) return;
    var picked = $("q").picked;   // Enter again on a suggestion: no lookup needed
    if (picked) { selectPoint(picked.lat, picked.lon, true, picked.label); return; }
    var ll = /^(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)$/.exec(q);   // "lat, lon": no lookup needed
    if (ll) {
      if (Math.abs(+ll[1]) > 90 || Math.abs(+ll[2]) > 180) { searchMsg("Latitude is ±90, longitude ±180."); return; }
      selectPoint(+ll[1], +ll[2], true);
      return;
    }
    searchMsg("Searching…");
    var mine = ++choice;
    getJSON("/api/public/locate?q=" + encodeURIComponent(q)).then(function (r) {
      if (mine !== choice) return;
      selectPoint(r.lat, r.lon, true, q);
    }).catch(function (err) {
      if (mine !== choice) return;
      if (err.status === 404) {
        var still = function () { return mine === choice; };
        return $("q").offer(q, err.message, still).then(function (text) { if (still()) searchMsg(text); });
      }
      searchMsg(err.status === 429 ? busy("The place search", err) + " You can still enter lat, lon." : err.message);
    });
  });

  $("q").addEventListener("place", function (e) {
    $("q").blur();   // a phone's keyboard would cover the answer
    selectPoint(e.detail.lat, e.detail.lon, true, e.detail.label);
  });

  $("locate-me").addEventListener("click", function () {
    if (!navigator.geolocation) { searchMsg("This browser cannot share a location."); return; }
    searchMsg("Asking your device for its location…");
    var mine = ++choice;
    navigator.geolocation.getCurrentPosition(function (pos) {
      if (mine !== choice) return;
      // Rounded to 0.1° (about 10 km) before it leaves the browser.
      selectPoint(pos.coords.latitude, pos.coords.longitude, true, "Your location");
    }, function () {
      if (mine !== choice) return;
      searchMsg("Location was not shared. Search for a place or click the map instead.");
    }, { maximumAge: 600000, timeout: 15000 });
  });

  // ── Photos that members share ──────────────────────────────────────────────
  // One soft patch per place, with the number of photos there.  A place is the
  // centre of a square of about 50 km (the server blurs it).  Places whose
  // patches would overlap at this zoom share one, with their sum.
  var photoLayer = L.layerGroup().addTo(map);
  var photos = [];
  function showOne(p, alone) {
    $("photos-grid").hidden = true;
    $("photo-one").hidden = false;
    $("photo-back").hidden = alone;
    showPhoto(p);
    if (!alone) $("photo-back").focus();
  }
  function showPhotos(group) {
    $("photos-grid").hidden = false;
    $("photo-one").hidden = true;
    $("photo-big").removeAttribute("src");
    $("photos-title").textContent = group.length === 1 ? "1 photo" : group.length + " photos";
    photoThumbs($("photos-grid"), group, function (p) { showOne(p, false); });
    if (group.length === 1) showOne(group[0], true);
    var d = $("photos");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  }
  $("photo-back").addEventListener("click", function () {
    $("photo-one").hidden = true;
    $("photos-grid").hidden = false;
  });
  function drawPhotos() {
    photoLayer.clearLayers();
    if (!$("photos-toggle").checked) return;
    var groups = [];
    photos.forEach(function (p) {
      var at = map.project([p.lat, p.lon]);
      var near = groups.filter(function (g) { return g.at.distanceTo(at) < 60; })[0];
      if (near) near.photos.push(p); else groups.push({ at: at, photos: [p] });
    });
    groups.forEach(function (g) {
      var group = g.photos;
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
      $("photos-note").textContent = photos.length + " shared";
      drawPhotos();
    }).catch(function () {
      // 404: this server shows no photos, and the row stays away.
    });
  }
  $("photos-toggle").addEventListener("change", drawPhotos);
  map.on("zoomend", drawPhotos);
  $("photos-range").addEventListener("change", loadPhotos);

  // ── About ──────────────────────────────────────────────────────────────────
  function openAbout() {
    var d = $("about");
    if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  }
  $("about-open").addEventListener("click", openAbout);
  $("about").addEventListener("click", closeOutside);
  $("photos").addEventListener("click", closeOutside);

  // ── Start ──────────────────────────────────────────────────────────────────
  pickLayer();   // Firefox keeps the chosen layer over a reload
  var m = /^#(photo=)?(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$/.exec(location.hash);
  if (m && Math.abs(+m[2]) <= 90 && Math.abs(+m[3]) <= 180) {
    if (m[1]) {
      // "Show on map" in the gallery: the photo's patch, which may be of any night.
      $("photos-range").value = "0";
      state.fitted = true;  // or the first grid would zoom back out
      map.fitBounds([[+m[2], +m[3]], [+m[2], +m[3]]], Object.assign({ maxZoom: 7 }, free()));
    } else selectPoint(+m[2], +m[3], true, lastPlace.label(+m[2], +m[3]));
  } else if (lastPlace.get()) {
    var last = lastPlace.get();
    selectPoint(last.lat, last.lon, true, last.label);
  } else {
    // A signed-in member starts at their own first place.
    navMember.then(function (me) {
      var mine = me && me.subscriptions.filter(function (s) { return s.active; })[0];
      if (mine && !choice) selectPoint(mine.lat, mine.lon, false, mine.nickname || mine.address, true);
    });
  }
  refresh();
  setInterval(refresh, REFRESH_MS);
  setInterval(showUpdated, 60 * 1000);
})();
