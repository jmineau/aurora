/* Aurora admin page: renders GET /api/admin/overview, and adds a person.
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
    return new Date(s).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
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

  var alertColumns = [
    { label: "Checked", get: function (r) { return when(r.checked_at); } },
    { label: "Location", get: function (r) { return r.address || "–"; } },
    { label: "Score", cls: "num", get: function (r) { return num(r.visibility_score, 1); } },
    { label: "Kp", cls: "num", get: function (r) { return num(r.kp_index, 1); } },
    { label: "Aurora %", cls: "num", get: function (r) { return num(r.ovation_prob); } },
    { label: "Sight-line cloud %", cls: "num", get: function (r) { return num(r.cloud_cover); } }
  ];

  function render(d) {
    $("updated").textContent = "As of " + when(d.generated_at);
    var h = d.health, health = $("health");
    health.textContent = "";
    health.appendChild(card("Scheduler", h.scheduler_running ? pill("running", "good") : pill("stopped", "warn"),
      "every " + h.check_interval_minutes + " min"));
    health.appendChild(card("Last check", when(h.last_check_at)));
    health.appendChild(card("Active subscriptions", String(d.counts.subscriptions_active),
      d.counts.subscriptions_inactive + " inactive"));
    health.appendChild(card("Snapshots", String(d.counts.snapshots), d.counts.alerts + " alerted"));
    health.appendChild(card("Observations", String(d.counts.observations), "ground-truth labels"));
    health.appendChild(card("Calibration", h.calibration.active ? pill("active", "good") : pill("heuristic", "off"),
      h.calibration.active ? h.calibration.n_samples + " samples" : "no fit loaded"));
    health.appendChild(card("Mailbox (IMAP)", h.mailbox_enabled ? pill("polling", "good") : pill("off", "off")));
    health.appendChild(card("Failure notices", h.ntfy_enabled ? pill("ntfy on", "good") : pill("off", "off")));
    health.appendChild(card("Twilio signature", h.twilio_signature_validated ? pill("validated", "good") : pill("not checked", "warn")));

    table($("channels"), [
      { label: "Channel", get: function (r) { return r.channel; } },
      { label: "Status", get: function (r) { return r.sending ? pill("sending", "good") : pill("collect-only", "warn"); } },
      { label: "Active subscriptions", cls: "num", get: function (r) { return String(r.active_subscriptions); } }
    ], d.channels, "No channels.");

    table($("subscriptions"), [
      { label: "#", cls: "num", get: function (r) { return String(r.id); } },
      { label: "Channel", get: function (r) { return r.channel; } },
      { label: "Recipient", get: function (r) {
        var who = el("span", "", r.recipient_masked);
        if (r.email) who.title = r.email;
        return who;
      } },
      { label: "Location", get: function (r) { return r.address; } },
      { label: "Threshold", cls: "num", get: function (r) { return num(r.threshold); } },
      { label: "Status", get: function (r) { return r.active ? pill("active", "good") : pill("inactive", "off"); } },
      { label: "Last alert", get: function (r) { return when(r.last_alerted_at); } },
      { label: "Created", get: function (r) { return when(r.created_at); } }
    ], d.subscriptions, "No subscriptions yet.");

    table($("pairings"), [
      { label: "Conversation", get: function (r) { return r.conversation_masked; } },
      { label: "From", get: function (r) { return r.sender_masked || "–"; } },
      { label: "Last message", cls: "wrap", get: function (r) { return r.last_message || "–"; } },
      { label: "Last seen", get: function (r) { return when(r.last_seen_at); } }
    ], d.pairings, "No inReach is waiting to be paired.");

    table($("alerts"), alertColumns, d.recent_alerts, "No alerts yet.");
  }

  // Read at each use: the sign-in may have come or gone in another tab.
  function memberToken() {
    try { return localStorage.getItem("aurora-member-token"); } catch (e) { return null; }
  }

  function load() {
    $("updated").textContent = "Loading…";
    var headers = { Accept: "application/json" }, token = memberToken();
    // Its own header: Authorization is where the browser puts the admin password.
    if (token) headers["X-Member-Token"] = token;
    fetch("/api/admin/overview", { headers: headers, cache: "no-store" })
      .then(function (r) {
        if (r.status === 401) throw new Error("this page needs the admin's sign-in or password");
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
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
    fetch("/api/admin/people", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Member-Token": memberToken() || "" },
      cache: "no-store",
      body: JSON.stringify({ email: $("add-email").value })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        // The server's own sentence when it sent one (a validation error sends a list).
        if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "That did not work (HTTP " + r.status + ").");
        return d;
      });
    }).then(function (d) {
      note.textContent = "Invited " + d.recipient_masked + ". They show below once they add a place.";
      ev.target.reset();
      load();
    }).catch(function (e) { note.textContent = e.message; })
      .then(function () { button.disabled = false; });
  });
  $("reload").addEventListener("click", load);
  load();
})();
