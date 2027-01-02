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
  function when(iso, opts) { return forecastTime(iso, zone, opts); }
  function hour(iso) { return hourText(iso, zone); }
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
    $("night-guide").hidden = $("night-details").hidden = !dark;
    if (!dark) return;

    // One unit is one pixel, so the words keep their size on a phone and a wide screen.
    // Three rows over the same hours, each with its own scale.
    var L = 62, R = 54, W = Math.max(280, box.clientWidth), n = hours.length, w = (W - L - R) / n;
    var RATE = { y: 46, h: 70 }, ALT = { y: 158, h: 120 }, CLOUD = { y: 318, h: 24 }, H = 366;
    var top = Math.max(5, Math.max.apply(null, hours.map(function (h) { return h.rate; })));
    top = top <= 10 ? Math.ceil(top / 5) * 5 : top <= 50 ? Math.ceil(top / 10) * 10 : Math.ceil(top / 50) * 50;
    var x = function (i) { return L + i * w; };
    var yRate = function (v) { return RATE.y + RATE.h * (1 - v / top); };
    var yAlt = function (a) { return ALT.y + ALT.h * (1 - a / 90); };
    var best = hours.reduce(function (a, h) { return h.rate > a.rate ? h : a; }, hours[0]);
    var chart = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": $("tonight-text").textContent });
    function add(tag, attrs, title) { chart.appendChild(svg(tag, attrs, title)); }
    function words(text, x, y, anchor, cls) {
      var t = svg("text", { x: x, y: y, "text-anchor": anchor, "class": cls || "" });
      t.textContent = text;
      chart.appendChild(t);
    }

    // Twilight behind all three: none from 16 degrees down, full where no meteors are counted.
    var from = null;
    hours.forEach(function (h, i) {
      if (h.sun_alt <= -16) { from = null; return; }
      if (from === null) from = i;
      add("rect", { x: x(i), y: RATE.y, width: w, height: CLOUD.y + CLOUD.h - RATE.y, "class": "twilight",
        opacity: h.sun_alt > -6 ? 0.9 : 0.25 + 0.5 * (h.sun_alt + 16) / 10 });
      if (i === n - 1 || hours[i + 1].sun_alt <= -16) {
        // In a polar night the stretch around noon is both.
        words(from > 0 && i === n - 1 ? "Dawn" : from === 0 && i < n - 1 ? "Dusk" : "Twilight", (x(from) + x(i + 1)) / 2, 14, "middle");
      }
    });

    words("Meteors an hour", 0, RATE.y - 14, "start", "row");
    [0, top].forEach(function (v) {
      add("line", { x1: L, x2: W - R, y1: yRate(v), y2: yRate(v), "class": "grid" });
      words(v, L - 6, yRate(v) + 4, "end");
    });
    hours.forEach(function (h, i) {
      var tip = hour(h.time) + ": " + (h.sun_alt > -6 ? "too bright" : about(h.rate));
      add("rect", { x: x(i) + 1, y: yRate(h.rate), width: Math.max(1, w - 2), height: RATE.y + RATE.h - yRate(h.rate),
        "class": "bar" + (h === best && best.rate >= 1 ? " on" : "") }, tip);
    });
    if (best.rate >= 1) words(rounded(best.rate), x(hours.indexOf(best)) + w / 2, yRate(best.rate) - 4, "middle", "row");
    else words("fewer than 1 all night", (L + W - R) / 2, RATE.y + RATE.h / 2 + 4, "middle");

    words("Height in the sky", 0, ALT.y - 14, "start", "row");
    [[0, "Horizon"], [45, "45°"], [90, "Overhead"]].forEach(function (mark) {
      add("line", { x1: L, x2: W - R, y1: yAlt(mark[0]), y2: yAlt(mark[0]), "class": "grid" });
      words(mark[1], L - 6, yAlt(mark[0]) + 4, "end");
    });
    // Drawn only while the thing is above the horizon, and named where its line ends.
    var names = [];
    [["radiant_alt", "radiant", "Radiant"], ["moon_alt", "moon", "Moon"]].forEach(function (line) {
      var path = "", pen = false, end = null;
      hours.forEach(function (h, i) {
        var a = h[line[0]];
        if (a === null || a <= 0) { pen = false; return; }
        path += (pen ? "L" : "M") + (x(i) + w / 2).toFixed(1) + " " + yAlt(a).toFixed(1);
        pen = true;
        end = { text: line[2], x: i === n - 1 ? W - R + 6 : x(i) + w / 2 + 6, y: yAlt(a) + 4 };
      });
      if (!end) return;
      add("path", { d: path, "class": "line " + line[1], fill: "none" });
      names.push(end);
    });
    if (names.length > 1 && Math.abs(names[0].x - names[1].x) < 50 && Math.abs(names[0].y - names[1].y) < 15) {
      var low = names[0].y > names[1].y ? 0 : 1;   // the lower line's name gives way
      names[low].y = names[1 - low].y + 15;
    }
    names.forEach(function (name) { words(name.text, name.x, name.y, "start", "row"); });

    words("Cloud cover", 0, CLOUD.y - 12, "start", "row");
    var each = Math.ceil(32 / w), step = Math.ceil(52 / w);   // no more words than fit, "10:30pm" too
    hours.forEach(function (h, i) {
      if (h.cloud !== null) {
        add("rect", { x: x(i) + 1, y: CLOUD.y, width: Math.max(1, w - 2), height: CLOUD.h, "class": "cloud", opacity: 0.06 + 0.36 * h.cloud / 100 });
      }
      if (i % each === 0) words(h.cloud === null ? "–" : h.cloud + "%", x(i) + w / 2, CLOUD.y + 16, "middle", "row");
      if (i % step === 0) words(hour(h.time).replace(/\s/g, "").toLowerCase(), x(i) + w / 2, H - 6, "middle");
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

  var night = null;   // what the chart shows, to draw it again at another width
  window.addEventListener("resize", function () { if (night && !$("tonight").hidden) drawNight(night); });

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
    $("tonight").hidden = false;   // before the chart, which is drawn to the width it has
    drawNight(d);
    night = d;
  }

  // ── Each shower ────────────────────────────────────────────────────────────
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

  // One line of the list, which opens for the rest.  `most` is the highest ZHR of the
  // list: every bar has the same scale, so the showers can be compared.
  function showerRow(s, most, best) {
    var look = s.peak_night, more = el("details", "shower"), row = el("summary");
    var date = el("span", "date", day(look ? look.time : s.peak));
    if (look && look.rate > 0) date.appendChild(el("small", null, hour(look.time)));
    row.appendChild(date);

    var text;
    if (s.peak_reason === "radiant") text = "Never rises at this latitude.";
    else if (s.peak_reason === "daylight") text = "It does not get dark enough here around the peak.";
    else if (s.peak_reason === "past") text = "The peak night is over.";
    else text = limit(look, true);
    var name = el("span", "name");
    name.appendChild(el("h3", null, s.name));
    if (s.active) name.appendChild(el("span", "pill good", "Active now"));
    if (s === best) name.appendChild(el("span", "pill", "Best here"));
    name.appendChild(el("small", null, text));
    row.appendChild(name);

    var bar = el("span", "rates"), rate = look ? look.rate : 0;
    [["zhr", s.zhr], ["here", rate]].forEach(function (part) {
      var fill = el("i", part[0]);
      fill.style.width = Math.min(100, part[1] / most * 100) + "%";
      bar.appendChild(fill);
    });
    row.appendChild(bar);
    var count = el("span", "count");
    count.appendChild(el("b", null, s.peak_reason === "past" ? "over" : !look ? "0" : rate < 1 ? "under 1" : "about " + rounded(rate)));
    if (s.peak_reason !== "past") {
      count.appendChild(el("small", null, " of " + s.zhr));
      count.appendChild(el("span", "sr", " meteors an hour under a perfect sky"));
    }
    row.appendChild(count);
    more.appendChild(row);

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
    return more;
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
      var most = Math.max.apply(null, d.showers.map(function (s) { return s.zhr; }));
      var best = d.showers.filter(function (s) { return s.peak_night && s.peak_night.rate >= 1; })
        .sort(function (a, b) { return b.peak_night.rate - a.peak_night.rate; })[0];
      d.showers.forEach(function (s) { list.appendChild(showerRow(s, most, best)); });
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
