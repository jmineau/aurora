/* Aurora admin page: renders GET /api/admin/overview and /calibration, adds a person,
   and pairs or tests an inReach.
   Two ways in: the browser sends the Basic credentials it was given for /admin,
   or this page sends the sign-in the account page stored (the admin's own).
   Everything is inserted with textContent (inReach messages are untrusted text). */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  // The API's DB timestamps are naive UTC; mark them so Date() doesn't read them as local.
  function when(iso) {
    if (!iso) return "–";
    var s = /[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z";
    var d = new Date(s), o = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
    if (d.getFullYear() !== new Date().getFullYear()) o.year = "numeric";
    return d.toLocaleString([], o);
  }
  var num = function (v, d) { return v === null || v === undefined ? "–" : Number(v).toFixed(d || 0); };
  function pill(text, kind) { return el("span", "pill " + kind, text); }

  function card(label, value, note) {
    var c = el("div", "card");
    c.appendChild(el("div", "stat-label", label));
    var v = el("div", "stat-value");
    if (value instanceof Node) v.appendChild(value); else v.textContent = value;
    c.appendChild(v);
    if (note) c.appendChild(el("div", "stat-note", note));
    return c;
  }

  function table(target, columns, rows, empty) {
    target.textContent = "";
    if (!rows.length) { target.appendChild(el("div", "empty", empty)); return; }
    var t = el("table"), head = el("tr");
    columns.forEach(function (c) { head.appendChild(el("th", c.cls || "", c.label)); });
    t.appendChild(el("thead")).appendChild(head);
    var body = t.appendChild(el("tbody"));
    rows.forEach(function (r) {
      var tr = el("tr");
      columns.forEach(function (c) {
        var td = el("td", c.cls || "");
        var v = c.get(r);
        if (v instanceof Node) td.appendChild(v); else td.textContent = v;
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    target.appendChild(t);
  }

  // What became of a send: a pill, and beside a failed one the reason.
  function sendState(r) {
    var kinds = { sent: "good", collected: "off", failed: "warn" };
    if (!r.delivery_status) return "–";
    var box = el("span");
    box.appendChild(pill(r.delivery_status === "collected" ? "collect-only" : r.delivery_status,
      kinds[r.delivery_status] || "off"));
    // The notification that went with a mail: "shown" is the phone's own word for it.
    if (r.push) {
      box.appendChild(document.createTextNode(" "));
      box.appendChild(pill("notification " + r.push, r.push === "shown" ? "good" : "off"));
    }
    if (r.delivery_error) box.appendChild(document.createTextNode(" " + r.delivery_error));
    return box;
  }

  var alertColumns = [
    { label: "Checked", get: function (r) { return when(r.checked_at); } },
    { label: "Location", get: function (r) { return r.address || "–"; } },
    { label: "To", get: function (r) { return r.recipient ? r.channel + " " + r.recipient : "–"; } },
    { label: "Send", cls: "wrap", get: sendState },
    { label: "Score", cls: "num", get: function (r) { return num(r.visibility_score, 1); } },
    { label: "Kp", cls: "num", get: function (r) { return num(r.kp_index, 1); } },
    { label: "Aurora %", cls: "num", get: function (r) { return num(r.ovation_prob); } },
    { label: "Sight-line cloud %", cls: "num", get: function (r) { return num(r.cloud_cover); } }
  ];

  // Sends one satellite message, which its owner pays for: the button says so.
  function testButton(id, note) {
    var b = el("button", "btn", "Send a test (1 message)");
    b.type = "button";
    b.addEventListener("click", function () {
      b.disabled = true;
      note.textContent = "Sending…";
      send("/api/admin/inreach/" + id + "/test")
        .then(function (d) { note.textContent = "Garmin took the test for " + d.conversation_masked + "."; })
        // Without the server's own answer (a dropped connection, a proxy that gave up) it may have gone out.
        .catch(function (e) {
          note.textContent = e.message + (e.answered ? "" : " The message may still have been sent: check the device before pressing again.");
        })
        .then(function () { b.disabled = false; });
    });
    return b;
  }
  function status() {
    var note = el("p", "fine");
    note.setAttribute("role", "status");
    return note;
  }
  function testCell(r) {
    if (!r.conversation_id) return "";
    var box = el("div"), note = status();
    box.appendChild(testButton(r.conversation_id, note));
    box.appendChild(note);
    return box;
  }
  function pairCell(r) {
    var box = el("div"), form = box.appendChild(el("form", "search")), note = status();
    var place = form.appendChild(el("input")), go = form.appendChild(el("button", "btn main", "Subscribe"));
    place.type = "text";
    place.required = true;
    place.maxLength = 200;
    place.autocomplete = "off";
    place.placeholder = "A place, or lat,lon";
    place.setAttribute("aria-label", "The place this device gets alerts for");
    go.type = "submit";
    form.appendChild(testButton(r.id, note));
    box.appendChild(note);
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      go.disabled = true;
      note.textContent = "Looking the place up…";
      // The device then shows under Subscriptions, so the page is drawn again.
      send("/api/admin/inreach/" + r.id + "/subscribe", { place: place.value }).then(load)
        .catch(function (e) { note.textContent = e.message; go.disabled = false; });
    });
    return box;
  }

  // The member page's own words for a member's channels; the others keep their key.
  function channelName(c) { return { email: "Email", push: "App" }[c] || c; }

  function render(d) {
    // Pairing and a test take the admin's sign-in, not the password.
    var signedIn = !!memberToken();
    $("updated").textContent = "As of " + when(d.generated_at);
    $("pairings-box").hidden = !d.pairings.length;
    var h = d.health, health = $("health");
    health.textContent = "";
    health.appendChild(card("Scheduler", h.scheduler_running ? pill("running", "good") : pill("stopped", "warn"),
      "every " + h.check_interval_minutes + " min"));
    health.appendChild(card("Last check", when(h.last_check_at)));
    health.appendChild(card("Active subscriptions", String(d.counts.subscriptions_active),
      d.counts.subscriptions_inactive + " inactive"));
    health.appendChild(card("Snapshots", String(d.counts.snapshots), d.counts.alerts + " alerted"));
    health.appendChild(card("Mailbox (IMAP)", h.mailbox_enabled ? pill("polling", "good") : pill("off", "off")));
    health.appendChild(card("Failure notices", h.ntfy_enabled ? pill("ntfy on", "good") : pill("off", "off")));
    health.appendChild(card("Twilio signature", h.twilio_signature_validated ? pill("validated", "good") : pill("not checked", "warn")));

    table($("channels"), [
      { label: "Channel", get: function (r) { return channelName(r.channel); } },
      { label: "Status", get: function (r) { return r.sending ? pill("sending", "good") : r.channel === "push" ? pill("off", "off") : pill("collect-only", "warn"); } },
      // A place with Email and App counts in both rows; App also says how many phones it reaches.
      { label: "Active subscriptions", cls: "num", get: function (r) { return r.active_subscriptions + (r.devices === null ? "" : " (" + r.devices + (r.devices === 1 ? " device)" : " devices)")); } }
    ], d.channels, "No channels.");

    table($("subscriptions"), [
      { label: "#", cls: "num", get: function (r) { return String(r.id); } },
      { label: "Channels", get: function (r) { return r.uses.map(channelName).join(", "); } },
      { label: "Recipient", get: function (r) { return r.recipient; } },
      { label: "Location", get: function (r) { return r.address; } },
      { label: "Threshold", cls: "num", get: function (r) { return num(r.threshold); } },
      { label: "Status", get: function (r) { return r.active ? pill("active", "good") : pill("inactive", "off"); } },
      { label: "Last alert", get: function (r) { return when(r.last_alerted_at); } },
      { label: "Created", get: function (r) { return when(r.created_at); } }
    ].concat(signedIn && d.subscriptions.some(function (r) { return r.conversation_id; })
      ? [{ label: "inReach", cls: "wrap", get: testCell }] : []), d.subscriptions, "No subscriptions yet.");

    table($("pairings"), [
      { label: "Conversation", get: function (r) { return r.conversation_masked; } },
      { label: "From", get: function (r) { return r.sender_masked || "–"; } },
      { label: "Last message", cls: "wrap", get: function (r) { return r.last_message || "–"; } },
      { label: "Last seen", get: function (r) { return when(r.last_seen_at); } }
    ].concat(signedIn ? [{ label: "Pair it", cls: "wrap", get: pairCell }] : []),
    d.pairings, "No inReach is waiting to be paired.");

    table($("alerts"), alertColumns, d.recent_alerts, "No alerts yet.");
  }

  // One row of a plot: a name, marks on a line from lo to hi, and a word at the end.
  function track(plot, name, marks, lo, hi, end) {
    plot.appendChild(el("span", "", name));
    var line = plot.appendChild(el("div", "track"));
    marks.forEach(function (m) {
      var dot = line.appendChild(el("span", "mark " + m.cls));
      dot.style.left = 100 * (m.at - lo) / (hi - lo) + "%";
      dot.title = m.title;
    });
    plot.appendChild(el("span", "", end));
  }
  function axis(plot, texts) {
    plot.appendChild(el("span"));
    var row = plot.appendChild(el("div", "axis"));
    texts.forEach(function (t) { row.appendChild(el("span", "", t)); });
    plot.appendChild(el("span"));
  }
  function key(target, marks) {
    var row = target.appendChild(el("div", "key"));
    marks.forEach(function (m) {
      var item = row.appendChild(el("span"));
      item.appendChild(el("span", "mark " + m[0]));
      item.appendChild(document.createTextNode(m[1]));
    });
  }
  var FACTORS = { ovation: "Aurora in view", kp: "Kp", cloud: "Cloud", aod: "Haze", elev: "Elevation",
    moon: "Moonlight", lp: "Light pollution", pwv: "Humidity", horiz: "Terrain" };

  function renderCalibration(d) {
    var box = $("calibration"), used = d.in_use.active;
    box.textContent = "";
    var cards = box.appendChild(el("div", "cards"));
    cards.appendChild(card("In use", used ? pill("fitted", "good") : pill("hand weights", "off"),
      used ? d.in_use.n_samples + " labels, " + when(d.in_use.trained_at) : "no fit loaded"));
    [["Saw aurora", d.seen], ["Saw nothing", d.blank]].forEach(function (k) {
      var bar = el("div", "meter");
      bar.appendChild(el("i")).style.width = 100 * Math.min(k[1] / d.needed, 1) + "%";
      cards.appendChild(card(k[0], k[1] + (k[1] < d.needed ? " of " + d.needed : ""))).appendChild(bar);
    });
    cards.appendChild(card("Waiting", String(d.waiting), "for the archives"));
    if (d.skill) {
      cards.appendChild(card("Brier score", d.skill.brier.toFixed(3),
        "lower is better; " + d.skill.brier_of_average.toFixed(3) + " knows nothing"));
      cards.appendChild(card("AUC", d.skill.roc_auc.toFixed(2), "1 is best; 0.5 knows nothing"));
    }

    box.appendChild(el("h3", "sec", "Score on the nights people reported"));
    if (d.labels.length) {
      var nights = box.appendChild(el("div", "plot"));
      [["Saw aurora", true], ["Saw nothing", false]].forEach(function (k) {
        var mine = d.labels.filter(function (l) { return l.saw_aurora === k[1]; });
        track(nights, k[0], mine.map(function (l) {
          return { at: l.score, cls: "label" + (k[1] ? " seen" : ""), title: "Score " + l.score.toFixed(0) };
        }), 0, 100, String(mine.length));
      });
      axis(nights, ["0", "50", "100"]);
    } else box.appendChild(el("p", "fine", "No reports with conditions yet."));

    box.appendChild(el("h3", "sec", "Weights"));
    var all = d.weights.reduce(function (a, w) { return a.concat(w.in_use, w.fitted); }, [0, 1]);
    var lo = Math.min.apply(null, all), hi = Math.max.apply(null, all);
    var weights = box.appendChild(el("div", "plot"));
    d.weights.forEach(function (w) {
      track(weights, FACTORS[w.factor] || w.factor, [
        { at: w.in_use, cls: "", title: "In use: " + w.in_use.toFixed(2) },
        { at: w.fitted, cls: "fitted", title: "Fitted: " + w.fitted.toFixed(2) }
      ], lo, hi, w.in_use.toFixed(2) + " → " + w.fitted.toFixed(2));
    });
    axis(weights, [lo.toFixed(1), hi.toFixed(1)]);
    key(box, [["", "in use"], ["fitted", "fitted to these reports" + (d.skill ? "" : ", too few to use yet")]]);

    if (d.skill) {
      box.appendChild(el("h3", "sec", "When the fit said this chance, how often was it seen?"));
      var said = box.appendChild(el("div", "plot"));
      d.skill.reliability.forEach(function (r) {
        track(said, Math.round(100 * r.mean_predicted) + "%", [
          { at: r.mean_predicted, cls: "", title: "Said " + Math.round(100 * r.mean_predicted) + "%" },
          { at: r.observed_freq, cls: "fitted", title: "Seen " + Math.round(100 * r.observed_freq) + "%" }
        ], 0, 1, "seen " + Math.round(100 * r.observed_freq) + "%, " + r.count + (r.count === 1 ? " night" : " nights"));
      });
      axis(said, ["0%", "50%", "100%"]);
      key(box, [["", "said"], ["fitted", "seen"]]);
    }
  }

  // Read at each use: the sign-in may have come or gone in another tab.
  function memberToken() {
    try { return localStorage.getItem("aurora-member-token"); } catch (e) { return null; }
  }

  function get(path, token) {
    var headers = { Accept: "application/json" };
    // Its own header: Authorization is where the browser puts the admin password.
    if (token) headers["X-Member-Token"] = token;
    return fetch(path, { headers: headers, cache: "no-store" }).then(function (r) {
      if (r.status === 401) throw new Error("this page needs the admin's sign-in or password");
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
  }
  // A change: the admin's sign-in in its header, and the server's own sentence when it refuses.
  function send(path, body) {
    return fetch(path, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Member-Token": memberToken() || "" },
      cache: "no-store",
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        // A validation error sends a list, not a sentence.
        if (r.ok) return d;
        var e = new Error(typeof d.detail === "string" ? d.detail : "That did not work (HTTP " + r.status + ").");
        e.answered = typeof d.detail === "string";
        throw e;
      });
    });
  }
  function load() {
    $("updated").textContent = "Loading…";
    var token = memberToken();
    // On its own: the first fit after a restart takes a few seconds.
    get("/api/admin/calibration", token).then(renderCalibration).catch(function (e) {
      $("calibration").textContent = "Could not load: " + e.message;
    });
    get("/api/admin/overview", token)
      .then(function (d) {
        render(d);
        // Adding a person takes the admin's sign-in, not the password.
        $("add").hidden = !token;
      })
      .catch(function (e) {
        $("add").hidden = true;
        $("updated").textContent = "Could not load: " + e.message;
      });
  }
  $("add-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var button = ev.target.querySelector("button"), note = $("add-message");
    button.disabled = true;
    note.textContent = "Sending the invite…";
    send("/api/admin/people", { email: $("add-email").value }).then(function (d) {
      note.textContent = "Invited " + d.recipient_masked + ". They show below once they add a place.";
      ev.target.reset();
      load();
    }).catch(function (e) { note.textContent = e.message; })
      .then(function () { button.disabled = false; });
  });
  $("reload").addEventListener("click", load);
  load();
})();
