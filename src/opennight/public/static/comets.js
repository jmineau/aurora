/* The comets page: the bright comets from one place over the coming nights.
   Everything is built with DOM calls and textContent. */
(function () {
  "use strict";
  var SVG = "http://www.w3.org/2000/svg";
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function svg(tag, attrs, text) {
    var n = document.createElementNS(SVG, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (text !== undefined) n.textContent = text;
    return n;
  }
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

  // ── Words ──────────────────────────────────────────────────────────────────
  var zone = null;   // the place's time zone: its nights are told in its own clock
  function when(iso, opts) {
    if (zone) opts.timeZone = zone;
    try { return new Date(iso).toLocaleString([], opts); }
    catch (e) { delete opts.timeZone; return new Date(iso).toLocaleString([], opts); }
  }
  function clock(iso) { return when(iso, { hour: "numeric", minute: "2-digit" }); }
  // A night's date is a calendar day, the same everywhere.
  function plainDay(date, opts) {
    opts.timeZone = "UTC";
    return new Date(date + "T12:00:00Z").toLocaleDateString([], opts);
  }
  function night(date) { return plainDay(date, { weekday: "short", day: "numeric", month: "short" }); }
  function compass(az) { return ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"][Math.round(az / 45) % 8]; }
  function mag(m) { return m.toFixed(1); }
  function title(c) { return c.name ? "Comet " + c.name : c.designation; }

  var CLOUDY = 70;   // percent of opaque cloud from which a night is called cloudy
  function cloudy(n) { return n.cloud !== null && n.cloud >= CLOUDY; }
  var PILLS = {
    eye: ["By eye", "good"], binoculars: ["Binoculars", "warn"],
    telescope: ["Telescope", "off"], down: ["Not up", "off"]
  };

  function verdict(n, tonight) {
    var on = tonight ? "tonight" : "on " + night(n.date);
    if (n.verdict === "eye") return "You can see it by eye " + on + ".";
    if (n.verdict === "binoculars") return "Binoculars needed from your place " + on + ".";
    return "Too faint for binoculars from your place " + on + ".";
  }
  function where(n) {
    var text = "Look " + compass(n.az) + " around " + clock(n.best) + ", " + Math.round(n.alt) +
      "° above the horizon. A fist at arm's length covers about 10°.";
    if (n.verdict !== "eye") {
      text += " It should be magnitude " + mag(n.magnitude) + " (smaller is brighter); a comet there needs " + mag(n.needed) +
        " or brighter to show by eye from here" +
        (n.needed_dark - n.needed >= 0.5 ? ", " + mag(n.needed_dark) + " under a dark sky" : "") + ".";
    }
    if (cloudy(n)) text += " Cloud is forecast then: " + n.cloud + "%.";
    return text;
  }

  // ── Where to look ──────────────────────────────────────────────────────────
  function wrap(deg) { return ((deg + 540) % 360) - 180; }
  // The stretch of the path, a point every 15 minutes, that the best time is in.
  function stretch(path, best) {
    var at = +new Date(best), mid = 0, gap = 16 * 60000;
    path.forEach(function (p, i) { if (+new Date(p.time) === at) mid = i; });
    var a = mid, b = mid;
    while (a > 0 && new Date(path[a].time) - new Date(path[a - 1].time) <= gap) a--;
    while (b < path.length - 1 && new Date(path[b + 1].time) - new Date(path[b].time) <= gap) b++;
    return path.slice(a, b + 1);
  }

  function drawSky(c, n) {
    var W = 640, H = 270, G = 240;   // G: the horizon
    var pts = c.path.length ? stretch(c.path, n.best) : [];
    var highest = Math.max.apply(null, pts.map(function (p) { return p.alt; }).concat(n.alt));
    var top = Math.max(30, Math.ceil((highest + 6) / 10) * 10);
    var xs = W / 90, ys = (G - 12) / top;   // a quarter of the horizon across
    var x = function (az) { return W / 2 + wrap(az - n.az) * xs; };
    var y = function (alt) { return G - alt * ys; };
    var chart = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": where(n) });

    chart.appendChild(svg("rect", { x: 0, y: 0, width: W, height: G, rx: 8, "class": "sky" }));
    for (var a = 10; a < top; a += 10) {
      chart.appendChild(svg("line", { x1: 0, x2: W, y1: y(a), y2: y(a), "class": "grid" }));
      chart.appendChild(svg("text", { x: 6, y: y(a) - 4 }, a + "°"));
    }
    chart.appendChild(svg("rect", { x: 0, y: G, width: W, height: H - G, "class": "ground" }));
    ["N", "NE", "E", "SE", "S", "SW", "W", "NW"].forEach(function (name, k) {
      if (Math.abs(wrap(k * 45 - n.az)) > 43) return;
      chart.appendChild(svg("text", { x: x(k * 45), y: G + 19, "text-anchor": "middle", "class": "compass" }, name));
    });

    if (pts.length > 1) {
      var d = pts.map(function (p, i) { return (i ? "L" : "M") + x(p.az).toFixed(1) + " " + y(p.alt).toFixed(1); }).join("");
      chart.appendChild(svg("path", { d: d, "class": "way", fill: "none" }));
      [pts[0], pts[pts.length - 1]].forEach(function (p, i) {
        if (Math.abs(new Date(p.time) - new Date(n.best)) < 20 * 60000) return;   // the comet itself is drawn there
        chart.appendChild(svg("circle", { cx: x(p.az), cy: y(p.alt), r: 2.5, "class": "end" }));
        chart.appendChild(svg("text", { x: x(p.az) + (i ? 8 : -8), y: y(p.alt) + 4, "text-anchor": i ? "start" : "end" }, clock(p.time)));
      });
    }
    // The tail points away from the sun, which is below the horizon.
    var away = Math.atan2(-(n.alt - n.sun_alt) * ys, wrap(n.az - n.sun_az) * xs) * 180 / Math.PI;
    var comet = svg("g", { transform: "translate(" + x(n.az).toFixed(1) + " " + y(n.alt).toFixed(1) + ") rotate(" + away.toFixed(1) + ")" });
    comet.appendChild(svg("path", { d: "M0 -4L64 -11L64 11L0 4Z", "class": "tail" }));
    comet.appendChild(svg("circle", { r: 5, "class": "head" }));
    chart.appendChild(comet);
    chart.appendChild(svg("text", { x: x(n.az), y: y(n.alt) + 22, "text-anchor": "middle", "class": "best" }, clock(n.best)));
    return chart;
  }

  // ── How bright it should be ────────────────────────────────────────────────
  function drawCurve(c, n, now) {
    var W = 640, H = 200, L = 30, R = 12, T = 12, B = 24;
    var lines = n ? [n.needed, n.needed_dark] : [];
    var all = c.curve.map(function (p) { return p.magnitude; }).concat(lines);
    var lo = Math.floor(Math.min.apply(null, all) - 0.5), hi = Math.ceil(Math.max.apply(null, all) + 0.5);
    var x = function (i) { return L + (W - L - R) * i / (c.curve.length - 1); };
    var y = function (m) { return T + (H - T - B) * (m - lo) / (hi - lo); };   // brighter is up
    var today = 0;
    c.curve.forEach(function (p, i) {
      if (Math.abs(new Date(p.date) - now) < Math.abs(new Date(c.curve[today].date) - now)) today = i;
    });
    var last = c.curve.length - 1;
    var chart = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Expected magnitude from " + plainDay(c.curve[0].date, { day: "numeric", month: "short" }) + " to " +
        plainDay(c.curve[last].date, { day: "numeric", month: "short" }) + ": " + mag(c.curve[0].magnitude) + ", now " +
        mag(c.curve[today].magnitude) + ", then " + mag(c.curve[last].magnitude) + "." });
    for (var m = lo; m <= hi; m += hi - lo > 8 ? 2 : 1) {
      chart.appendChild(svg("line", { x1: L, x2: W - R, y1: y(m), y2: y(m), "class": "grid" }));
      chart.appendChild(svg("text", { x: L - 5, y: y(m) + 3, "text-anchor": "end" }, m));
    }
    [[0, "start"], [today, "middle"], [last, "end"]].forEach(function (t) {
      chart.appendChild(svg("text", { x: x(t[0]), y: H - 7, "text-anchor": t[1] },
        t[0] === today ? "today" : plainDay(c.curve[t[0]].date, { day: "numeric", month: "short" })));
    });
    chart.appendChild(svg("line", { x1: x(today), x2: x(today), y1: T, y2: H - B, "class": "now" }));
    if (n) {
      chart.appendChild(svg("line", { x1: L, x2: W - R, y1: y(n.needed), y2: y(n.needed), "class": "here" }));
      chart.appendChild(svg("line", { x1: L, x2: W - R, y1: y(n.needed_dark), y2: y(n.needed_dark), "class": "dark" }));
    }
    chart.appendChild(svg("path", { fill: "none", "class": "expected",
      d: c.curve.map(function (p, i) { return (i ? "L" : "M") + x(i).toFixed(1) + " " + y(p.magnitude).toFixed(1); }).join("") }));
    return chart;
  }

  // ── One comet ──────────────────────────────────────────────────────────────
  function card(label, value, note) {
    var c = el("div", "card");
    c.appendChild(el("div", "stat-label", label));
    c.appendChild(el("div", "stat-value", value));
    c.appendChild(el("div", "stat-label", note));
    return c;
  }
  function box(heading) {
    var s = el("section", "box");
    s.appendChild(el("h3", "sec", heading));
    return s;
  }

  function article(c, d) {
    var art = el("article", "comet");
    var h = el("h2", null, title(c) + " ");
    if (c.name) h.appendChild(el("span", "designation", c.designation));
    art.appendChild(h);

    // The first night it can be looked for at all.
    var shown = c.nights.filter(function (n) { return n.verdict !== "down"; })[0];
    var top = el("section", "box verdict");
    var mark = { eye: "good", binoculars: "warn" }[shown && !cloudy(shown) ? shown.verdict : "down"] || "off";
    top.appendChild(el("i", "dot " + mark));
    var say = top.appendChild(el("div"));
    if (shown) {
      say.appendChild(el("strong", null, verdict(shown, shown === c.nights[0])));
      say.appendChild(el("p", null, where(shown)));
    } else {
      say.appendChild(el("strong", null, "Not up in a dark sky from your place in the next " + c.nights.length + " nights."));
      say.appendChild(el("p", null, "It is too close to the sun in the sky, or below your horizon while it is dark, or it does not get dark here."));
    }
    art.appendChild(top);

    var cards = art.appendChild(el("div", "cards"));
    cards.appendChild(card("Expected brightness", "mag " + mag(c.magnitude), "a forecast; smaller is brighter"));
    if (shown) {
      cards.appendChild(card("Needed to show by eye here", "mag " + mag(shown.needed), "at the best time; " + mag(shown.needed_dark) + " under a dark sky"));
      cards.appendChild(card("Moon", shown.moon + "% lit", shown.moon_up ? "up at the best time" : "down at the best time"));
      cards.appendChild(card("Cloud", shown.cloud === null ? "–" : shown.cloud + "%", shown.cloud === null ? "no forecast that far ahead" : "toward the comet at the best time"));
    }

    if (shown) {
      var sky = box("Where to look, facing " + compass(shown.az));
      sky.appendChild(el("div", "chart comet-sky")).appendChild(drawSky(c, shown));
      sky.appendChild(el("p", "fine", "The sun is " + Math.round(-shown.sun_alt) + "° below the horizon at " + clock(shown.best) +
        ". The tail points away from the sun; how long it is cannot be forecast."));
      art.appendChild(sky);
    }

    var nights = box("The coming nights");
    var table = el("table"), head = el("tr"), body = el("tbody");
    [["Night"], ["Best time"], ["Height", "num"], ["Brightness", "num"], ["Moon"], ["Cloud", "num"], [""]].forEach(function (col) {
      head.appendChild(el("th", col[1], col[0]));
    });
    table.appendChild(el("thead")).appendChild(head);
    c.nights.forEach(function (n) {
      var tr = el("tr"), up = n.verdict !== "down";
      tr.appendChild(el("td", null, night(n.date)));
      tr.appendChild(el("td", null, up ? clock(n.best) : "–"));
      tr.appendChild(el("td", "num", up ? Math.round(n.alt) + "°" : "–"));
      tr.appendChild(el("td", "num", mag(n.magnitude)));
      tr.appendChild(el("td", null, up ? n.moon + "%, " + (n.moon_up ? "up" : "down") : "–"));
      tr.appendChild(el("td", "num", n.cloud === null ? "–" : n.cloud + "%"));
      var pill = up && cloudy(n) ? ["Cloudy", "off"] : PILLS[n.verdict];
      tr.appendChild(el("td")).appendChild(el("span", "pill " + pill[1], pill[0]));
      body.appendChild(tr);
    });
    table.appendChild(body);
    nights.appendChild(el("div", "table-wrap")).appendChild(table);
    nights.appendChild(el("p", "fine", d.cloud_forecast
      ? "Cloud is forecast about three days ahead. After that the answer assumes a clear sky."
      : "No cloud forecast could be had: every night assumes a clear sky."));
    art.appendChild(nights);

    var curve = box("How bright it should be");
    curve.appendChild(el("div", "chart comet-curve")).appendChild(drawCurve(c, shown, +new Date(d.computed_at)));
    var key = el("ul", "key");
    [["k-expected", "Expected"], ["k-here", "Needed by eye at your place"], ["k-dark", "Needed under a dark sky"]].forEach(function (k) {
      if (!shown && k[0] !== "k-expected") return;
      var li = el("li");
      li.appendChild(el("i", k[0]));
      li.appendChild(document.createTextNode(k[1]));
      key.appendChild(li);
    });
    curve.appendChild(key);
    curve.appendChild(el("p", "fine", "A comet's brightness is hard to forecast: the line is often wrong by a magnitude or more. " +
      "Closest to the sun on " + plainDay(c.perihelion, { day: "numeric", month: "short", year: "numeric" }) + ", at " +
      c.perihelion_distance + " au. Now " + c.sun_distance + " au from the sun and " + c.earth_distance + " au from the Earth, " +
      c.elongation + "° from the sun in the sky. Its orbit was read from NASA on " +
      plainDay(d.elements_at.slice(0, 10), { day: "numeric", month: "short", year: "numeric" }) + "."));
    art.appendChild(curve);
    return art;
  }

  // Why the brightest comet is not one to look for.
  function notShown(c, limit) {
    var over = c.magnitude - limit;
    // Bright enough, so it is the sun.  A magnitude rounded to the limit can be either.
    if (over < 0 || (over === 0 && c.elongation < 11)) return "is too close to the sun in the sky";
    var times = Math.pow(10, 0.4 * over);   // five magnitudes are a factor of 100 in brightness
    return "should be " + (times < 1.5 ? "just" : "about " + Math.round(times) + " times") + " too faint";
  }

  function render(d, admin) {
    var list = $("comets");
    list.textContent = "";
    var bright = d.comets.filter(function (c) { return c.bright; });
    $("none").hidden = bright.length > 0;
    $("admin-note").hidden = bright.length > 0 || !admin;
    if (!bright.length) {
      var c = d.comets[0];
      $("none-text").textContent = (c ? "The brightest, " + title(c) + (c.name ? " (" + c.designation + ")" : "") +
        ", " + notShown(c, d.bright_magnitude) + ". " : "") +
        "When there is one to look for, this page and the menu will show it.";
    }
    // The admin sees the page filled in for the comet that comes closest, to check it.
    (bright.length ? bright : admin ? d.comets : []).forEach(function (c) { list.appendChild(article(c, d)); });
  }

  // ── A place ────────────────────────────────────────────────────────────────
  var asked = 0;
  var choice = 0;   // counts the places asked for: a slow lookup must not replace a newer one
  function show(lat, lon, label, home) {
    choice++;
    lat = Math.round(lat * 10) / 10; lon = Math.round(lon * 10) / 10;   // as the server rounds: about 10 km
    var given = label;
    label = label || lat + ", " + lon;
    var mine = ++asked;
    // A member's own place opens by itself and stays out of the address bar, which people copy.
    if (!home) {
      history.replaceState(null, "", "#" + lat + "," + lon);
      lastPlace.set(lat, lon, given);
    }
    $("message").textContent = "Working out the sky at " + label + "…";
    Promise.all([getJSON("/api/public/comets?lat=" + lat + "&lon=" + lon), navMember]).then(function (got) {
      if (mine !== asked) return;
      zone = got[0].timezone;
      $("message").textContent = "Showing " + label + ".";
      render(got[0], !!(got[1] && got[1].is_admin));
    }).catch(function (err) {
      if (mine !== asked) return;
      $("comets").textContent = "";   // they are of the place before
      $("none").hidden = $("admin-note").hidden = true;
      $("message").textContent = err.status === 429
        ? "Too many places were looked up just now. Try again later."
        : "The comets did not load: " + err.message;
    });
  }

  // The same search as the map's: a name, or "lat, lon".
  function searchMsg(text) { $("search-msg").textContent = text || ""; }
  document.addEventListener("pointerdown", function () { searchMsg(""); });
  $("search").addEventListener("submit", function (e) {
    e.preventDefault();
    var q = $("q").value.trim();
    if (q.length < 2) return;
    var picked = $("q").picked;   // Enter again on a suggestion: no lookup needed
    if (picked) { searchMsg(""); show(picked.lat, picked.lon, picked.label); return; }
    var ll = /^(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)$/.exec(q);
    if (ll) {
      if (Math.abs(+ll[1]) > 90 || Math.abs(+ll[2]) > 180) { searchMsg("Latitude is ±90, longitude ±180."); return; }
      show(+ll[1], +ll[2]);
      return;
    }
    searchMsg("Searching…");
    var mine = ++choice;
    getJSON("/api/public/locate?q=" + encodeURIComponent(q)).then(function (r) {
      if (mine !== choice) return;
      searchMsg("");
      show(r.lat, r.lon, q);
    }).catch(function (err) {
      if (mine !== choice) return;
      if (err.status === 404) {
        var still = function () { return mine === choice; };
        return $("q").offer(q, err.message, still).then(function (text) { if (still()) searchMsg(text); });
      }
      searchMsg(err.status === 429 ? "Too many place searches right now. You can still enter lat, lon." : err.message);
    });
  });
  $("q").addEventListener("place", function (e) {
    searchMsg("");
    $("q").blur();   // a phone's keyboard would cover the answer
    show(e.detail.lat, e.detail.lon, e.detail.label);
  });
  $("locate-me").addEventListener("click", function () {
    if (!navigator.geolocation) { searchMsg("This browser cannot share a location."); return; }
    searchMsg("Asking your device for its location…");
    var mine = ++choice;
    navigator.geolocation.getCurrentPosition(function (pos) {
      if (mine !== choice) return;
      searchMsg("");
      show(pos.coords.latitude, pos.coords.longitude, "your location");
    }, function () {
      if (mine !== choice) return;
      searchMsg("Location was not shared. Search for a place instead.");
    }, { maximumAge: 600000, timeout: 15000 });
  });

  // ── Start: the place in the address, else the last one, else a member's first ──
  function fromHash() {
    var m = /^#(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$/.exec(location.hash);
    if (m && Math.abs(+m[1]) <= 90 && Math.abs(+m[2]) <= 180) {
      show(+m[1], +m[2], lastPlace.label(+m[1], +m[2]));
      return true;
    }
    return false;
  }
  window.addEventListener("hashchange", fromHash);
  if (fromHash()) return;
  var last = lastPlace.get();
  if (last) show(last.lat, last.lon, last.label);
  else {
    navMember.then(function (me) {
      var mine = me && me.subscriptions.filter(function (s) { return s.active; })[0];
      if (mine && !choice) show(mine.lat, mine.lon, mine.nickname || mine.address, true);
    });
  }
})();
