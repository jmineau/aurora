/* Suggests places while someone types in an input marked data-places.  A pick
   fills the input, is its `picked` ({ lat, lon, label }) until the text is
   changed, and fires a "place" event on it with the same.
   Without an answer from the server the input works as before.
   Where a page's own search for *q* finds nothing, `input.offer(q, text, still)`
   lists the US addresses like it, and resolves to the line to show.  That is
   *text* itself when there are none, or when the person has moved on: changed
   the input, gone to another field, or done what makes *still* answer false. */
(function () {
  "use strict";
  var WAIT_MS = 300;   // the server's place service is a free one: ask when the typing pauses

  document.querySelectorAll("input[data-places]").forEach(function (input) {
    var list = document.createElement("ul");
    var places = [], at = -1, timer = null, asked = 0;
    list.className = "suggestions";
    list.id = input.id + "-places";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    input.parentNode.appendChild(list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", list.id);
    input.setAttribute("aria-expanded", "false");

    function show(found, title) {
      places = found;
      list.classList.toggle("offer", !!title);   // shows the label as a heading
      list.setAttribute("aria-label", title || "Places");
      list.textContent = "";
      places.forEach(function (p, i) {
        var li = document.createElement("li");
        li.id = list.id + "-" + i;
        li.textContent = p.label;
        li.setAttribute("role", "option");
        li.addEventListener("click", function () { pick(i); });
        list.appendChild(li);
      });
      list.hidden = !places.length;
      input.setAttribute("aria-expanded", String(!list.hidden));
      mark(-1);
      // After the page's own message, which can push the list down.
      requestAnimationFrame(function () { list.scrollIntoView({ block: "nearest" }); });
    }
    function mark(i) {
      at = i;
      for (var k = 0; k < list.children.length; k++) list.children[k].setAttribute("aria-selected", String(k === i));
      if (i < 0) input.removeAttribute("aria-activedescendant");
      else {
        input.setAttribute("aria-activedescendant", list.id + "-" + i);
        list.children[i].scrollIntoView({ block: "nearest" });
      }
    }
    function close() {
      clearTimeout(timer);
      asked++;   // an answer still on its way comes too late
      show([]);
    }
    function pick(i) {
      var place = places[i];
      input.value = place.label;
      input.picked = place;
      close();
      input.dispatchEvent(new CustomEvent("place", { detail: place }));
    }

    input.addEventListener("input", function () {
      clearTimeout(timer);
      input.picked = null;
      mark(-1);   // the list is still the old text's: Enter must not pick from it
      var q = input.value.trim(), mine = ++asked;
      if (q.length < 3 || /^[-\d.,\s]+$/.test(q)) { show([]); return; }   // too short, or coordinates
      timer = setTimeout(function () {
        fetch("/api/public/places?q=" + encodeURIComponent(q)).then(function (r) {
          return r.ok ? r.json() : { places: [] };
        }).then(function (d) { if (mine === asked) show(d.places); }).catch(function () {});
      }, WAIT_MS);
    });
    input.offer = function (q, text, still) {
      if (input.value.trim() !== q) return Promise.resolve(text);
      var mine = ++asked;
      return fetch("/api/public/places?address=true&q=" + encodeURIComponent(q)).then(function (r) {
        return r.ok ? r.json() : { places: [] };
      }).then(function (d) {
        var at = document.activeElement;
        var elsewhere = at && at !== input && at.matches("input, select, textarea");
        if (mine !== asked || !d.places.length || elsewhere || (still && !still())) return text;
        input.focus();   // leaving the input closes the list
        show(d.places, "Did you mean:");
        return "That address is not on the map. Pick one like it from the list.";
      }).catch(function () { return text; });
    };
    input.addEventListener("keydown", function (e) {
      if (list.hidden) return;
      var n = places.length;
      if (e.key === "ArrowDown") mark((at + 1) % n);
      else if (e.key === "ArrowUp") mark(at <= 0 ? n - 1 : at - 1);
      else if (e.key === "Enter" && at >= 0) pick(at);
      else if (e.key === "Escape") close();
      else return;
      e.preventDefault();
    });
    // The press on a suggestion must not take the focus first: that would close the list.
    list.addEventListener("mousedown", function (e) { e.preventDefault(); });
    input.addEventListener("blur", close);
    if (input.form) input.form.addEventListener("submit", close);
  });
})();
