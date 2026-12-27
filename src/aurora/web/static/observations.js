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
    photo(o);
    $("detail").showModal();
  }

  // ── The report's one photo ────────────────────────────────────────────────
  var shown = null;          // the observation in the detail
  var turn = 0;              // counts what the box was asked to show: a late answer is dropped
  var PHOTO_BYTES = 3000000; // the server's limit (member.py)
  // path: "" for the photo itself, "/public" for showing it to everyone.
  function send(method, o, body, path) {
    var headers = { Authorization: "Bearer " + token };
    if (path) headers["Content-Type"] = "application/json";
    return fetch("/api/member/observations/" + o.id + "/photo" + (path || ""), {
      method: method,
      headers: headers,
      body: body,
      cache: "no-store"
    }).then(function (r) {
      if (r.ok) return r;
      return r.json().catch(function () { return {}; }).then(function (j) {
        throw new Error(typeof j.detail === "string" ? j.detail : "That did not work (HTTP " + r.status + ").");
      });
    });
  }
  // One request at a time: the server would take two, and the box would not
  // know which answer is the last.
  function busy(on, text) {
    $("photo-file").disabled = $("photo-remove").disabled = $("photo-public").disabled = on;
    $("photo-problem").textContent = text;
  }
  // A server that keeps no photos says photo: null, and the box stays away.
  function photo(o) {
    shown = o;
    var mine = ++turn;
    var img = $("detail-photo");
    img.hidden = true;
    img.removeAttribute("src");
    $("photo-box").hidden = o.photo === null;
    $("photo-remove").hidden = $("photo-share").hidden = !o.photo;
    $("photo-public").checked = o.public;
    $("photo-label").textContent = o.photo ? "Replace the photo" : "Add a photo";
    busy(false, "");
    if (!o.photo) return;
    // Fetched with the token and shown as a data: address: an <img> cannot
    // send the token, and the page's policy allows no blob: images.
    send("GET", o).then(function (r) { return r.blob(); }).then(function (blob) {
      var reader = new FileReader();
      reader.onload = function () {
        if (mine !== turn) return;
        img.src = reader.result;
        img.hidden = false;
      };
      reader.readAsDataURL(blob);
    }).catch(function (e) { if (mine === turn) busy(false, e.message); });
  }
  // At most 2400 px on the long side, as a JPEG.  Drawing it again also drops
  // what the camera wrote into the file: where, when and with which phone.
  function shrink(file, quality) {
    // Inside a promise: a browser without createImageBitmap throws here.
    return Promise.resolve().then(function () { return createImageBitmap(file); }).then(function (pic) {
      var scale = Math.min(1, 2400 / Math.max(pic.width, pic.height));
      var canvas = document.createElement("canvas");
      canvas.width = Math.round(pic.width * scale);
      canvas.height = Math.round(pic.height * scale);
      canvas.getContext("2d").drawImage(pic, 0, 0, canvas.width, canvas.height);
      pic.close();
      return new Promise(function (done) { canvas.toBlob(done, "image/jpeg", quality); });
    }, function () {
      throw new Error("That file could not be read as a picture.");
    }).then(function (blob) {
      if (blob && blob.size <= PHOTO_BYTES) return blob;
      // A noisy night sky compresses badly: once more, harder.
      if (blob && quality > 0.5) return shrink(file, 0.5);
      throw new Error("That picture could not be made small enough.");
    });
  }
  // After a request for report o: show what is now true, unless the detail
  // has moved on to another report.
  function settle(o, mine, has, text) {
    // A new photo, and no photo, are private again.
    if (has !== null) { o.photo = has; o.public = false; }
    if (mine !== turn) return;
    photo(o);
    busy(false, text);
    // "Remove" hides itself: keep the keyboard somewhere.
    $("photo-file").focus();
  }
  $("photo-file").addEventListener("change", function () {
    var o = shown, mine = turn, file = this.files[0];
    // Emptied now: picking the same file again after a failure must count.
    this.value = "";
    if (!o || !file) return;
    busy(true, "Sending the photo...");
    shrink(file, 0.8).then(function (blob) { return send("PUT", o, blob); }).then(function () {
      settle(o, mine, true, "");
    }, function (e) { settle(o, mine, null, e.message); });
  });
  $("photo-remove").addEventListener("click", function () {
    var o = shown, mine = turn;
    busy(true, "Removing the photo...");
    send("DELETE", o).then(function () {
      settle(o, mine, false, "");
    }, function (e) { settle(o, mine, null, e.message); });
  });
  $("share-about-open").addEventListener("click", function () { $("share-about").showModal(); });
  // A click on the dimmed page around a pop-up closes it. A click on the pop-up's
  // own padding also has the pop-up as its target, hence the edges.
  function closeOutside(e) {
    var r = this.getBoundingClientRect();
    if (e.target === this && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) this.close();
  }
  $("detail").addEventListener("click", closeOutside);
  $("share-about").addEventListener("click", closeOutside);
  // Ticking the box is the agreement to the rules, as the line under it says.
  $("photo-public").addEventListener("change", function () {
    var o = shown, mine = turn, on = this.checked;
    busy(true, "");
    send(on ? "PUT" : "DELETE", o, on ? JSON.stringify({ agree: true }) : undefined, "/public").then(function () {
      o.public = on;
      if (mine === turn) busy(false, on ? "Everyone can see this photo now." : "Only you can see this photo now.");
    }, function (e) {
      if (mine !== turn) return;
      $("photo-public").checked = o.public;
      busy(false, e.message);
    });
  });
  $("detail").addEventListener("close", function () { shown = null; turn += 1; });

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
    // /account signs out a token that no longer works, and shows the sign-in form.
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
