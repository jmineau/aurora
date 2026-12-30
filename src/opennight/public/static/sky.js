/* The sky chart.  Plain JS and inline SVG; no build step.
   The server (/api/public/sky) says where the moon and planets are and how
   faint a star the sky shows, in 15-minute steps; this page places the stars
   of sky_stars.json with sky_math.js and draws.  All text goes in through
   textContent. */
(function () {
  "use strict";

  var SVG = "http://www.w3.org/2000/svg";
  var R = 100;            // the horizon's radius, in the chart's own units
  var NAMED = 1.5;        // stars this bright get their name on the chart and in the list
  var math = skyMath;

  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function svg(tag, attrs, parent, text) {
    var n = document.createElementNS(SVG, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (text) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }
  function show(node, on) { if (on) node.removeAttribute("display"); else node.setAttribute("display", "none"); }
  function getJSON(url) {
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      if (r.ok) return r.json();
      return r.json().catch(function () { return {}; }).then(function (body) {
        var err = new Error(typeof body.detail === "string" ? body.detail : "HTTP " + r.status);
        err.status = r.status;
        throw err;
      });
    });
  }
  function coord(lat, lon) {
    return Math.abs(lat).toFixed(1) + "°" + (lat < 0 ? "S" : "N") + ", " + Math.abs(lon).toFixed(1) + "°" + (lon < 0 ? "W" : "E");
  }
  function where(alt, az) { return Math.round(alt) + "° up in the " + math.compass(az); }
  function magnitude(m) { return "magnitude " + m.toFixed(1).replace("-", "−"); }

  var state = {
    place: null,     // { lat, lon, label }
    catalog: null,   // sky_stars.json
    data: null,      // the night from the server
    stars: null,     // [ra, dec] of date for each star of the catalog
    faint: null,     // [ra, dec, magnitude] of date for each of its faint stars
    shown: null,     // the place `data` is for
    cloud: { place: null, hours: {} },   // forecast cloud cover by the hour's time in ms, and the place it is for
    asked: 0,        // counts the nights asked for: only the answer to the last is drawn
    spots: []        // what is drawn now, for a tap: { x, y, text }
  };

  // ── The chart's fixed parts ────────────────────────────────────────────────
  var chart = $("chart");
  var clip = svg("clipPath", { id: "dome" }, svg("defs", {}, chart));
  svg("circle", { r: R }, clip);
  svg("circle", { r: R, "class": "dome" }, chart);
  [30, 60].forEach(function (alt) { svg("circle", { r: (90 - alt) / 90 * R, "class": "ring" }, chart); });
  [["N", 0], ["E", 90], ["S", 180], ["W", 270]].forEach(function (p) {
    var at = math.xy(-6.5, p[1], R);
    svg("text", { x: at[0], y: at[1], "class": "point" }, chart, p[0]);
  });
  var layers = {};
  ["aurora", "faint", "lines", "stars", "names", "bodies"].forEach(function (name) {
    layers[name] = svg("g", name === "bodies" || name === "names" ? {} : { "clip-path": "url(#dome)" }, chart);
  });
  // The faint stars are thousands: one path of dots for each size, not an element each.
  var FAINT = [3.5, 4, 4.5, 5, 5.5, 6, 9].map(function (upTo, k) {
    return { upTo: upTo, path: svg("path", { "class": "faint-stars", "stroke-width": (1.5 - 0.17 * k).toFixed(2), opacity: (1 - 0.1 * k).toFixed(1) }, layers.faint) };
  });
  var auroraArc = svg("path", { "class": "aurora" }, layers.aurora);
  var ring = svg("circle", { r: 5, "class": "picked", display: "none" }, chart);
  var bodies = [];   // one per body of the server's list, made when the first night arrives

  function buildCatalog(catalog) {
    state.catalog = catalog;
    catalog.dots = catalog.stars.map(function (s) {
      return svg("circle", { r: Math.max(0.5, 2.3 - 0.42 * s[2]).toFixed(2), "class": "star" }, layers.stars);
    });
    catalog.labels = catalog.stars.map(function (s) {
      return s[3] && s[2] <= NAMED ? svg("text", { "class": "name" }, layers.names, s[3]) : null;
    });
    catalog.figures.forEach(function (f) {
      f.segments = f[1].map(function () { return svg("line", { "class": "figure" }, layers.lines); });
      f.label = svg("text", { "class": "figure-name" }, layers.names, f[0]);
    });
  }

  function buildBodies(data) {
    bodies = data.bodies.map(function (name, k) {
      var g = svg("g", {}, layers.bodies);
      if (k === 0) {
        svg("circle", { r: 4.5, "class": "moon-dark" }, g);
        svg("path", { d: math.moonPath(data.moon_lit, 4.5), "class": "moon-lit" }, g);
      } else {
        svg("circle", { r: 2.6, "class": "planet " + name.toLowerCase() }, g);
      }
      return { name: name, g: g, label: svg("text", { "class": "name body" }, layers.bodies, name) };
    });
  }

  // ── Drawing one moment ─────────────────────────────────────────────────────
  function stepTime(i) { return Date.parse(state.data.start) + i * state.data.step_minutes * 60000; }

  function clock(ms) {
    var zone = state.data.timezone;
    try {
      return new Intl.DateTimeFormat([], { weekday: "short", hour: "2-digit", minute: "2-digit", timeZone: zone || "UTC" })
        .format(new Date(ms)) + (zone ? "" : " UTC");
    } catch (e) {  // a zone this browser does not know
      return new Date(ms).toISOString().slice(11, 16) + " UTC";
    }
  }

  function draw() {
    var data = state.data, catalog = state.catalog;
    if (!data || !catalog) return;
    var i = +$("time").value, step = data.steps[i], lat = data.lat;
    var limit = $("dark").checked ? step.limit_dark : step.limit;
    var withLines = $("lines").checked;
    var spots = state.spots = [];
    // What a tap said was of another time.
    if (!ring.hasAttribute("display")) $("pick").textContent = "Tap a star or a planet for its name.";
    show(ring, false);

    // Stars: gone below the horizon, faint when the sky is too bright for them.
    var at = state.stars.map(function (s) {
      var aa = math.altaz(s[0], s[1], lat, step.lst);
      return { alt: aa[0], az: aa[1], xy: math.xy(aa[0], aa[1], R) };
    });
    var named = [];
    catalog.stars.forEach(function (s, k) {
      var p = at[k], dot = catalog.dots[k], seen = s[2] <= limit;
      show(dot, p.alt > 0);
      if (catalog.labels[k]) show(catalog.labels[k], p.alt > 0 && seen);
      if (p.alt <= 0) return;
      dot.setAttribute("cx", p.xy[0].toFixed(1));
      dot.setAttribute("cy", p.xy[1].toFixed(1));
      dot.setAttribute("class", seen ? "star" : "star faint");
      if (catalog.labels[k]) {
        catalog.labels[k].setAttribute("x", (p.xy[0] + 3.5).toFixed(1));
        catalog.labels[k].setAttribute("y", (p.xy[1] - 2).toFixed(1));
        if (seen) named.push(s[3] + " (" + where(p.alt, p.az) + ")");
      }
      spots.push({
        x: p.xy[0], y: p.xy[1],
        text: (s[3] || "A star") + ": " + magnitude(s[2]) + ", " + where(p.alt, p.az) + "." +
          (seen ? "" : " Too faint for this sky at this time.")
      });
    });

    // The faint stars, brightest first: only those this sky shows.
    var f = 0;
    FAINT.forEach(function (size) {
      var d = "";
      for (; f < state.faint.length && state.faint[f][2] <= Math.min(size.upTo, limit); f++) {
        var aa = math.altaz(state.faint[f][0], state.faint[f][1], lat, step.lst);
        if (aa[0] <= 0) continue;
        var q = math.xy(aa[0], aa[1], R);
        d += "M" + q[0].toFixed(1) + " " + q[1].toFixed(1) + "h0";
      }
      size.path.setAttribute("d", d);
    });

    // Constellations: a line shows while both its ends are near or above the horizon.
    var figures = [];
    catalog.figures.forEach(function (f) {
      var sx = 0, sy = 0, sz = 0;
      f[1].forEach(function (pair, k) {
        var a = at[pair[0]], b = at[pair[1]], line = f.segments[k];
        show(line, withLines && a.alt > -8 && b.alt > -8);
        line.setAttribute("x1", a.xy[0].toFixed(1)); line.setAttribute("y1", a.xy[1].toFixed(1));
        line.setAttribute("x2", b.xy[0].toFixed(1)); line.setAttribute("y2", b.xy[1].toFixed(1));
        // The name goes at the middle of the figure: the mean direction of its line ends.
        [a, b].forEach(function (p) {
          var c = Math.cos(p.alt * Math.PI / 180);
          sx += c * Math.sin(p.az * Math.PI / 180); sy += c * Math.cos(p.az * Math.PI / 180);
          sz += Math.sin(p.alt * Math.PI / 180);
        });
      });
      var alt = Math.atan2(sz, Math.sqrt(sx * sx + sy * sy)) * 180 / Math.PI;
      var az = (Math.atan2(sx, sy) * 180 / Math.PI + 360) % 360;
      var mid = math.xy(alt, az, R);
      show(f.label, withLines && alt > 12);
      f.label.setAttribute("x", mid[0].toFixed(1));
      f.label.setAttribute("y", mid[1].toFixed(1));
      if (alt > 12) figures.push(f[0]);
    });

    // The moon and the planets.
    var list = [];
    bodies.forEach(function (b, k) {
      var alt = step.alt[k], az = step.az[k], p = math.xy(alt, az, R);
      var seen = k === 0 || data.magnitudes[k] <= limit;
      show(b.g, alt > 0);
      show(b.label, alt > 0);
      var turn = k === 0 ? " rotate(" + math.sunward(alt, az, step.sun_alt, step.sun_az, R).toFixed(0) + ")" : "";
      b.g.setAttribute("transform", "translate(" + p[0].toFixed(1) + " " + p[1].toFixed(1) + ")" + turn);
      b.g.setAttribute("class", seen ? "" : "faint");
      b.label.setAttribute("x", (p[0] + (k === 0 ? 6 : 4)).toFixed(1));
      b.label.setAttribute("y", (p[1] - 2.5).toFixed(1));
      var what = k === 0 ? Math.round(data.moon_lit * 100) + "% lit" : magnitude(data.magnitudes[k]);
      var text = b.name + ": " + what + ", " +
        (alt > 0 ? where(alt, az) + (seen ? "" : ", too faint for this sky at this time") : "below the horizon");
      list.push(text);
      if (alt > 0) spots.push({ x: p[0], y: p[1], text: text + ".", body: true });
    });

    // Where aurora shows first: low toward the magnetic pole.
    show(auroraArc, data.aurora_az !== null);
    if (data.aurora_az !== null) {
      var d = "";
      for (var a = -40; a <= 40; a += 5) {
        var q = math.xy(2, data.aurora_az + a, R);
        d += (d ? "L" : "M") + q[0].toFixed(1) + " " + q[1].toFixed(1);
      }
      auroraArc.setAttribute("d", d);
    }

    // The same in words.
    var ms = stepTime(i);
    $("clock").textContent = clock(ms);
    $("time").setAttribute("aria-valuetext", clock(ms));
    $("time").style.setProperty("--at", (i - $("time").min) / Math.max(1, $("time").max - $("time").min) * 100 + "%");
    $("seeing").textContent = (step.sun_alt >= 0 ? "The sun is up. " : (step.sun_alt > -18 ? "Twilight. " : "") +
      "Faintest star here: " + magnitude(step.limit) + ", about " + step.stars.toLocaleString() + " stars in reach. " +
      "From a dark place: " + magnitude(step.limit_dark) + ", about " + step.stars_dark.toLocaleString() + ". ") +
      (data.bortle_mapped ? "Light pollution here is Bortle " + Math.round(data.bortle) + " of 9."
        : "This server has no light pollution map, so a rural sky is assumed.");
    var cloud = state.cloud.place === state.shown ? state.cloud.hours[Math.floor(ms / 3600000) * 3600000] : undefined;
    $("cloud").textContent = cloud === undefined ? "" : "Cloud forecast for this hour: " + cloud + "%.";
    var up = $("up");
    up.textContent = "";
    list.forEach(function (text) { up.appendChild(el("li", null, text)); });
    up.appendChild(el("li", null, "Bright stars: " + (named.length ? named.join(", ") : "none") + "."));
    up.appendChild(el("li", null, "Constellations: " + (figures.length ? figures.join(", ") : "none") + "."));
    if (data.aurora_az !== null) {
      up.appendChild(el("li", null, "If there is aurora, it shows first low in the " + math.compass(data.aurora_az) + "."));
    }
  }

  // ── A tap names the nearest thing ──────────────────────────────────────────
  chart.addEventListener("click", function (e) {
    var pt = chart.createSVGPoint();
    pt.x = e.clientX; pt.y = e.clientY;
    var p = pt.matrixTransform(chart.getScreenCTM().inverse());
    var best = null, bestD = 9;   // within 9 units; a planet or the moon wins over a star beside it
    state.spots.forEach(function (s) {
      var d = Math.hypot(s.x - p.x, s.y - p.y) - (s.body ? 3 : 0);
      if (d < bestD) { best = s; bestD = d; }
    });
    show(ring, !!best);
    if (!best) return;
    ring.setAttribute("cx", best.x.toFixed(1));
    ring.setAttribute("cy", best.y.toFixed(1));
    $("pick").textContent = best.text;
  });

  // ── Loading a night ────────────────────────────────────────────────────────
  function nextDate(date) { return new Date(Date.parse(date + "T12:00:00Z") + 86400000).toISOString().slice(0, 10); }

  // `date` is the local date the night begins on; without one, the night that
  // is under way or coming, opened at the present time, or once it is dark.
  function load(date) {
    if (!state.catalog) return;   // called again when the star list is here
    var place = state.place, live = !date, asked = ++state.asked;
    $("message").textContent = "Working out the sky…";
    getJSON("/api/public/sky?lat=" + place.lat + "&lon=" + place.lon + (date ? "&date=" + date : "")).then(function (data) {
      if (asked !== state.asked) return;   // another place or night by now
      var range = math.nightRange(data.steps);
      var i = live ? Math.round((Date.now() - Date.parse(data.start)) / (data.step_minutes * 60000)) : 0;
      // The morning after: the night to show is the next one.
      if (live && range && i > range[1]) { load(nextDate(data.date)); return; }
      state.data = data;
      state.shown = place;
      state.stars = state.catalog.stars.map(function (s) { return math.ofDate(s[0], s[1], data.precession); });
      state.faint = [];
      for (var n = 0, raw = state.catalog.faint; n < raw.length; n += 3) {
        state.faint.push(math.ofDate(raw[n] / 10, raw[n + 1] / 10, data.precession).concat(raw[n + 2] / 10));
      }
      if (!bodies.length) buildBodies(data);
      bodies[0].g.lastChild.setAttribute("d", math.moonPath(data.moon_lit, 4.5));
      var first = range ? range[0] : 0, last = range ? range[1] : data.steps.length - 1;
      i = math.opening(data.steps, Math.max(first, Math.min(last, i)), last);
      $("time").min = first; $("time").max = last; $("time").value = i;
      $("date").value = data.date;
      $("place").textContent = place.label || coord(data.lat, data.lon);
      $("aurora-key").hidden = data.aurora_az === null;
      $("aurora-map").href = "/#" + data.lat + "," + data.lon;
      $("message").textContent = range ? "" : "The sun does not set here on this date.";
      $("sky").hidden = false;
      draw();
      // The forecast is of the coming night only: ask when that night is the one shown.
      if (state.cloud.place !== place && Math.abs(Date.parse(data.start) - Date.now()) <= 86400000) loadCloud(place);
    }).catch(function (err) {
      if (asked !== state.asked) return;
      if (state.data) $("date").value = state.data.date;   // the night still shown
      $("message").textContent = err.status === 429
        ? "The server is busy drawing charts. Try again in a minute." : "Could not work out the sky: " + err.message;
    });
  }

  function loadCloud(place) {
    state.cloud = { place: place, hours: {} };
    // The map's hourly outlook for the coming night; the chart does without it.
    getJSON("/api/public/tonight?lat=" + place.lat + "&lon=" + place.lon).then(function (t) {
      if (state.cloud.place !== place) return;
      t.hours.forEach(function (h) { state.cloud.hours[Date.parse(h.time)] = h.cloud; });
      draw();
    }).catch(function () {});
  }

  var choice = 0;   // counts the places asked for: a slow lookup must not replace a newer one
  function selectPlace(lat, lon, label, quiet) {
    choice++;
    // Rounded to 0.1° (about 10 km), like every point this site looks up.
    lat = Math.round(lat * 10) / 10;
    lon = Math.round(lon * 10) / 10;
    state.place = { lat: lat, lon: lon, label: label };
    // A member's own place opens by itself and stays out of the address bar, which people copy.
    if (!quiet) {
      history.replaceState(null, "", "#" + lat + "," + lon);
      lastPlace.set(lat, lon, label);
    }
    load();
  }

  // ── Controls ───────────────────────────────────────────────────────────────
  $("time").addEventListener("input", draw);
  $("lines").addEventListener("change", draw);
  $("dark").addEventListener("change", draw);
  $("date").addEventListener("change", function () { if ($("date").checkValidity() && state.place) load($("date").value); });
  $("now").addEventListener("click", function () { if (state.place) load(); });

  function searchMsg(text) { $("search-msg").textContent = text || ""; }
  document.addEventListener("pointerdown", function () { searchMsg(""); });
  $("search").addEventListener("submit", function (e) {
    e.preventDefault();
    var q = $("q").value.trim();
    if (q.length < 2) return;
    var picked = $("q").picked;   // Enter again on a suggestion: no lookup needed
    if (picked) { searchMsg(""); selectPlace(picked.lat, picked.lon, picked.label); return; }
    var ll = /^(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)$/.exec(q);   // "lat, lon": no lookup needed
    if (ll) {
      if (Math.abs(+ll[1]) > 90 || Math.abs(+ll[2]) > 180) { searchMsg("Latitude is ±90, longitude ±180."); return; }
      selectPlace(+ll[1], +ll[2]);
      return;
    }
    searchMsg("Searching…");
    var mine = ++choice;
    getJSON("/api/public/locate?q=" + encodeURIComponent(q)).then(function (r) {
      if (mine !== choice) return;
      searchMsg("");
      selectPlace(r.lat, r.lon, q);
    }).catch(function (err) {
      if (mine !== choice) return;
      searchMsg(err.status === 429 ? "Too many place searches right now. You can still enter lat, lon." : err.message);
    });
  });
  $("q").addEventListener("place", function (e) {
    searchMsg("");
    $("q").blur();   // a phone's keyboard would cover the answer
    selectPlace(e.detail.lat, e.detail.lon, e.detail.label);
  });
  $("locate-me").addEventListener("click", function () {
    if (!navigator.geolocation) { searchMsg("This browser cannot share a location."); return; }
    searchMsg("Asking your device for its location…");
    var mine = ++choice;
    navigator.geolocation.getCurrentPosition(function (pos) {
      if (mine !== choice) return;
      searchMsg("");
      selectPlace(pos.coords.latitude, pos.coords.longitude, "Your location");
    }, function () {
      if (mine !== choice) return;
      searchMsg("Location was not shared. Search for a place instead.");
    }, { maximumAge: 600000, timeout: 15000 });
  });

  // ── Start ──────────────────────────────────────────────────────────────────
  function fromHash() {
    var m = /^#(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$/.exec(location.hash);
    if (m && Math.abs(+m[1]) <= 90 && Math.abs(+m[2]) <= 180) {
      selectPlace(+m[1], +m[2], lastPlace.label(+m[1], +m[2]));
      return true;
    }
    return false;
  }
  getJSON("/static/sky_stars.json").then(function (catalog) {
    buildCatalog(catalog);
    window.addEventListener("hashchange", fromHash);
    if (state.place) { load(); return; }   // searched for while the list was loading
    if (fromHash()) return;
    var last = lastPlace.get();
    if (last) { selectPlace(last.lat, last.lon, last.label); return; }
    // A signed-in member starts at their own first place.
    navMember.then(function (me) {
      var mine = me && me.subscriptions.filter(function (s) { return s.active; })[0];
      if (mine && !choice) selectPlace(mine.lat, mine.lon, mine.address, true);
    });
  }).catch(function (err) { $("message").textContent = "The star list did not load: " + err.message; });
})();
