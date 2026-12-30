/* The meteor shower page: what the sky at one place allows, tonight and at each
   shower's peak.  Everything is built with DOM calls and textContent. */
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
  function svg(tag, attrs, title) {
    var n = document.createElementNS(SVG, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (title) { var t = document.createElementNS(SVG, "title"); t.textContent = title; n.appendChild(t); }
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
  function when(iso, opts, locale) {
    if (zone) opts.timeZone = zone;
    try { return new Date(iso).toLocaleString(locale || [], opts); }
    catch (e) { delete opts.timeZone; return new Date(iso).toLocaleString(locale || [], opts); }
  }
  // The server's hours are whole in UTC: half past in a zone like India's.
  function hour(iso) {
    var past = +when(iso, { minute: "numeric" }, "en");
    return when(iso, past ? { hour: "numeric", minute: "2-digit" } : { hour: "numeric" });
  }
  function day(iso) { return when(iso, { day: "numeric", month: "short" }); }
  // An activity date is a calendar day, the same everywhere.
  function plainDay(date) { return new Date(date + "T12:00:00Z").toLocaleDateString([], { day: "numeric", month: "short", timeZone: "UTC" }); }

  // A rate is an estimate: no decimals, and coarser steps as it grows.
  function rounded(rate) {
    if (rate < 10) return Math.round(rate);
    return rate < 50 ? Math.round(rate / 5) * 5 : Math.round(rate / 10) * 10;
  }
  function about(rate) { return rate < 1 ? "fewer than 1 an hour" : "about " + rounded(rate) + " an hour"; }
  function compass(az) { return ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"][Math.round(az / 45) % 8]; }
  // Said only before a shower starts, which is days before its peak.
  function inDays(iso) { return "peak in " + Math.round((new Date(iso) - Date.now()) / 86400000) + " days"; }

  var LIMITS = {
    radiant: "a low radiant", lp: "light pollution", moon: "moonlight",
    twilight: "twilight", cloud: "cloud"
  };
  // What holds the rate down most, when something does.
  function limit(look, atPeak) {
    if (look.radiant_alt <= 0) return "The radiant is below the horizon while it is dark.";
    if (look.factors[look.limit] >= 0.7) return "";
    if (look.limit === "activity") {
      return atPeak ? "The best hour here is well away from the peak."
        : "The shower is far from its peak.";
    }
    return "Held down most by " + LIMITS[look.limit] + ".";
  }
  var FACTORS = [
    ["activity", "Timing"], ["radiant", "Radiant height"], ["lp", "Light pollution"],
    ["moon", "Moonlight"], ["twilight", "Twilight"], ["cloud", "Cloud"]
  ];

  // ── Tonight ────────────────────────────────────────────────────────────────
  function drawNight(d) {
    var box = $("night-chart"), hours = d.hours;
    box.textContent = "";
    var dark = hours.some(function (h) { return h.sun_alt <= -6; });
    $("night-key").hidden = $("night-details").hidden = !dark;
    if (!dark) return;

    var W = 400, H = 190, L = 26, R = 28, T = 16, B = 22, n = hours.length;
    var w = (W - L - R) / n, plotH = H - T - B;
    var top = Math.max(5, Math.max.apply(null, hours.map(function (h) { return h.rate; })));
    top = top <= 10 ? Math.ceil(top / 5) * 5 : top <= 50 ? Math.ceil(top / 10) * 10 : Math.ceil(top / 50) * 50;
    var x = function (i) { return L + i * w; };
    var yRate = function (v) { return T + plotH * (1 - v / top); };
    var yAlt = function (a) { return T + plotH * (1 - a / 90); };
    var best = hours.reduce(function (a, h) { return h.rate > a.rate ? h : a; }, hours[0]);
    var chart = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": $("tonight-text").textContent });

    hours.forEach(function (h, i) {
      // Twilight behind the bars: none from 16 degrees down, full where no meteors are counted.
      if (h.sun_alt > -16) {
        chart.appendChild(svg("rect", { x: x(i), y: T, width: w, height: plotH, "class": "twilight",
          opacity: h.sun_alt > -6 ? 0.9 : 0.25 + 0.5 * (h.sun_alt + 16) / 10 }));
      }
      if (h.cloud !== null && h.cloud > 0) {
        chart.appendChild(svg("rect", { x: x(i), y: T - 9, width: w, height: 6, "class": "cloud", opacity: h.cloud / 100 }));
      }
    });
    [0, top / 2, top].forEach(function (v) {
      chart.appendChild(svg("line", { x1: L, x2: W - R, y1: yRate(v), y2: yRate(v), "class": "grid" }));
      var t = svg("text", { x: L - 4, y: yRate(v) + 3, "text-anchor": "end" }); t.textContent = v; chart.appendChild(t);
    });
    [0, 45, 90].forEach(function (a) {
      var t = svg("text", { x: W - R + 4, y: yAlt(a) + 3 }); t.textContent = a + "°"; chart.appendChild(t);
    });
    var step = n > 16 ? 3 : n > 8 ? 2 : 1;
    hours.forEach(function (h, i) {
      var tip = hour(h.time) + ": " + (h.sun_alt > -6 ? "too bright" : about(h.rate));
      chart.appendChild(svg("rect", { x: x(i) + 1, y: yRate(h.rate), width: Math.max(1, w - 2), height: T + plotH - yRate(h.rate),
        "class": "bar" + (h === best && best.rate >= 1 ? " on" : "") }, tip));
      if (i % step === 0) {
        var t = svg("text", { x: x(i) + w / 2, y: H - 8, "text-anchor": "middle" });
        t.textContent = hour(h.time).replace(/\s/g, "").toLowerCase();
        chart.appendChild(t);
      }
    });
    // Heights as lines, drawn only while the thing is above the horizon.
    [["radiant_alt", "radiant"], ["moon_alt", "moon"]].forEach(function (pair) {
      var path = "", pen = false;
      hours.forEach(function (h, i) {
        var a = h[pair[0]];
        if (a === null || a <= 0) { pen = false; return; }
        path += (pen ? "L" : "M") + (x(i) + w / 2).toFixed(1) + " " + yAlt(a).toFixed(1);
        pen = true;
      });
      if (path) chart.appendChild(svg("path", { d: path, "class": "line " + pair[1], fill: "none" }));
    });
    box.appendChild(chart);

    var rows = $("night-rows");
    rows.textContent = "";
    hours.forEach(function (h) {
      var tr = el("tr");
      tr.appendChild(el("td", null, hour(h.time)));
      [h.sun_alt > -6 ? "too bright" : h.rate < 1 ? "under 1" : String(rounded(h.rate)),
        h.radiant_alt === null ? "–" : h.radiant_alt > 0 ? Math.round(h.radiant_alt) + "°" : "down",
        h.moon_alt > 0 ? Math.round(h.moon_alt) + "°, " + h.moon + "% lit" : "down",
        h.cloud === null ? "no forecast" : h.cloud + "%",
        h.limiting_magnitude.toFixed(1)].forEach(function (text) { tr.appendChild(el("td", "num", text)); });
      rows.appendChild(tr);
    });
  }

  function showTonight(d) {
    var main = d.showers.filter(function (s) { return s.code === d.main; })[0];
    var active = d.showers.filter(function (s) { return s.active; });
    var best = d.hours.reduce(function (a, h) { return !a || h.rate > a.rate ? h : a; }, null);
    var text;
    if (!d.hours.length) text = "The sun does not set here in the next 24 hours.";
    else if (!d.hours.some(function (h) { return h.sun_alt <= -6; })) text = "It does not get dark enough here tonight to count meteors.";
    else if (!active.length) text = "No major shower is active tonight.";
    else if (!main || best.rate < 1) {
      text = "Not worth going out for: fewer than 1 shower meteor an hour all night.";
    } else {
      text = "Best around " + hour(best.time) + ": " + about(best.rate) +
        (d.main_share > 0.5 ? ", mainly " : "; the strongest is the ") + main.name + ". " +
        (main.tonight ? limit(main.tonight, false) : "");
    }
    text = text.trim();
    if (d.hours.length && !d.cloud_forecast) text += " No cloud forecast could be had: this assumes a clear sky.";
    // With its date: a tab found again the next day must not pass for that night.  A night
    // has the date of its evening, after midnight too: the day half a day before its first hour.
    $("tonight-title").textContent = "Tonight, " + day(d.hours.length
      ? new Date(d.hours[0].time) - 12 * 3600 * 1000 : d.computed_at);
    $("tonight-text").textContent = text;
    $("sky-text").textContent = "Light pollution: Bortle " + d.bortle + " of 9. Face the darkest part of the sky.";
    drawNight(d);
    $("tonight").hidden = false;
  }

  // ── Each shower ────────────────────────────────────────────────────────────
  function gapBar(label, value, share, cls) {
    var row = el("div", "gap-row");
    row.appendChild(el("span", null, label));
    var meter = el("div", "meter"), fill = el("i", cls);
    fill.style.width = Math.max(share > 0 ? 1 : 0, Math.min(100, share * 100)) + "%";
    meter.appendChild(fill);
    row.appendChild(meter);
    row.appendChild(el("b", null, value));
    return row;
  }

  function lookText(look) {
    var cloud = look.cloud === null ? "No cloud forecast that far ahead, so this assumes a clear sky."
      : "Cloud forecast: " + look.cloud + "%.";
    var radiant = look.radiant_alt > 0
      ? "The radiant is " + Math.round(look.radiant_alt) + "° up in the " + compass(look.radiant_az) + "."
      : "";
    var moon = look.moon_up ? "The moon is up, " + look.moon + "% lit." : "The moon is down.";
    return [radiant, moon, cloud].filter(Boolean).join(" ");
  }

  function factorChips(look) {
    var ul = el("ul", "chips small");
    FACTORS.forEach(function (f) {
      var v = look.factors[f[0]];
      if (f[0] === "cloud" && look.cloud === null) return;
      var li = el("li", v < 0.7 ? "low" : null, f[1] + " ×" + (v >= 0.995 ? "1" : v.toFixed(2)));
      ul.appendChild(li);
    });
    return ul;
  }

  function showerCard(s) {
    var card = el("article", "box shower");
    var head = el("div", "page-head");
    head.appendChild(el("h3", null, s.name));
    head.appendChild(el("span", "pill" + (s.active ? " good" : " off"), s.active ? "Active now" : inDays(s.peak)));
    card.appendChild(head);
    var look = s.peak_night, gap = el("div", "gap");
    gap.appendChild(gapBar("Perfect sky", String(s.zhr), 1, "zhr"));
    var here = look ? (look.rate < 1 ? "under 1" : "about " + rounded(look.rate)) : "0";
    gap.appendChild(gapBar("Your sky", s.peak_reason === "past" ? "over" : here,
      look ? look.rate / s.zhr : 0, "here"));
    card.appendChild(gap);

    var text;
    if (s.peak_reason === "radiant") text = "Never rises at this latitude.";
    else if (s.peak_reason === "daylight") text = "It does not get dark enough here around the peak.";
    else if (s.peak_reason === "past") text = "The peak night is over.";
    else if (look.radiant_alt <= 0) text = limit(look, true);
    else text = ("Best " + day(look.time) + ", around " + hour(look.time) + ". " + limit(look, true)).trim();
    card.appendChild(el("p", "why", text));

    var more = el("details");
    more.appendChild(el("summary", null, "Details"));
    more.appendChild(el("p", null, "Active " + plainDay(s.start) + " to " + plainDay(s.end) + ". Peak " + (s.peak_to_hour
      ? when(s.peak, { day: "numeric", month: "short", hour: "numeric" }) + " at this place's clock, give or take some hours."
      : day(s.peak) + ", give or take a day.")));
    if (look) {
      more.appendChild(el("p", null, lookText(look)));
      more.appendChild(factorChips(look));
    }
    // Not when tonight's best hour is the peak night's: that was just said.
    if (s.active && s.tonight && !(look && look.time === s.tonight.time)) {
      more.appendChild(el("p", null, ("Tonight: " + about(s.tonight.rate) + " around " + hour(s.tonight.time) + ". " + limit(s.tonight, false)).trim()));
    }
    more.appendChild(el("p", "fine", (s.note ? s.note + " " : "") + "Parent body: " + s.parent + ". Meteors enter at " +
      s.speed + " km/s. r = " + s.r + "."));
    card.appendChild(more);
    return card;
  }

  // ── A place ────────────────────────────────────────────────────────────────
  var asked = 0;
  var choice = 0;   // counts the places asked for: a slow lookup must not replace a newer one
  var shown = null;   // the place last asked for, and when
  // `again` asks once more for the place that is shown.  Nobody chose it: a lookup that
  // is still waiting stays good, and if no answer comes nothing is said or taken away.
  function show(lat, lon, label, home, again) {
    lat = Math.round(lat * 10) / 10; lon = Math.round(lon * 10) / 10;   // as the server rounds: about 10 km
    var given = label, before = shown;
    shown = { lat: lat, lon: lon, label: given, at: Date.now() };
    label = label || lat + ", " + lon;
    var mine = ++asked;
    // A member's own place opens by itself and stays out of the address bar, which people copy.
    if (!home) {
      history.replaceState(null, "", "#" + lat + "," + lon);
      lastPlace.set(lat, lon, given);
    }
    if (!again) {
      choice++;
      $("message").textContent = "Working out the sky at " + label + "…";
    }
    getJSON("/api/public/meteors?lat=" + lat + "&lon=" + lon).then(function (d) {
      if (mine !== asked) return;
      zone = d.timezone;
      $("message").textContent = "Showing " + label + ".";
      showTonight(d);
      var list = $("showers");
      list.textContent = "";
      d.showers.forEach(function (s) { list.appendChild(showerCard(s)); });
      $("showers-sec").hidden = false;
    }).catch(function (err) {
      if (mine !== asked) return;
      if (again) { shown.at = before.at; return; }   // the next time the tab is seen tries once more
      $("tonight").hidden = $("showers-sec").hidden = true;   // they are of the place before
      $("message").textContent = err.status === 429
        ? "Too many places were looked up just now. Try again later."
        : "The showers did not load: " + err.message;
    });
  }

  // A tab that comes back into view an hour later asks again: "tonight" may be another
  // night by now.  As a member's own place does, it leaves the address bar as it is.
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && shown && Date.now() - shown.at > 3600 * 1000) show(shown.lat, shown.lon, shown.label, true, true);
  });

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
      if (mine && !choice) show(mine.lat, mine.lon, mine.address, true);
    });
  }
})();
