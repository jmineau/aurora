/* Every page's links to the others.  A link stays hidden until its page is
   known to be there for this visitor.  `navMember` is a promise of the
   signed-in member (GET /api/member/me), or of null. */
var navMember = (function () {
  "use strict";
  function get(path, headers) {
    return fetch(path, { headers: headers }).then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }
  function show(id, on) { if (on) document.getElementById(id).hidden = false; }
  get("/api/public/pages", { Accept: "application/json" }).then(function (p) {
    show("gallery-link", p && p.gallery);
    show("comets-link", p && p.comets);
    show("member-link", p && p.member);
  });
  var token = null;
  try { token = localStorage.getItem("aurora-member-token"); } catch (e) {}
  if (!token) return Promise.resolve(null);
  return get("/api/member/me", { Accept: "application/json", Authorization: "Bearer " + token }).then(function (me) {
    show("admin-link", me && me.is_admin);
    show("comets-link", me && me.is_admin);   // the admin sees the page with no comet bright, too
    return me;
  });
})();

/* The place asked for last, for the other pages: kept until the tab is closed.
   A page opens at the place in its address, else at this one, else at a
   signed-in member's own. */
var lastPlace = {
  get: function () { try { return JSON.parse(sessionStorage.getItem("opennight-place")); } catch (e) { return null; } },
  set: function (lat, lon, label) {
    if (/^your location$/i.test(label)) label = undefined;   // they may be elsewhere by the next page
    try { sessionStorage.setItem("opennight-place", JSON.stringify({ lat: lat, lon: lon, label: label })); } catch (e) {}
  },
  forget: function () { try { sessionStorage.removeItem("opennight-place"); } catch (e) {} },
  // The name it was found by, when these are its coordinates.
  label: function (lat, lon) {
    var p = this.get();
    return p && p.lat === lat && p.lon === lon ? p.label : undefined;
  }
};

/* A click on the dimmed page around a pop-up closes it: a <dialog> listens
   for clicks with this.  A click on the pop-up's own padding also has the
   pop-up as its target, hence the edges. */
function closeOutside(e) {
  var r = this.getBoundingClientRect();
  if (e.target === this && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) this.close();
}

/* Opening the site clears its notifications: a phone keeps one, and the dot on
   the app's icon, until it is tapped or swiped away.  An alert's goes too; it
   is still answered by a reply to its mail or a report on My sky.  The
   installed app comes back without loading a page, hence the second call. */
(function () {
  "use strict";
  function clear() {
    if (document.visibilityState !== "visible" || !navigator.serviceWorker) return;
    navigator.serviceWorker.getRegistration().then(function (reg) {
      return reg ? reg.getNotifications() : [];
    }).then(function (all) { all.forEach(function (n) { n.close(); }); })
      .catch(function () {});  // the page works the same with them left
  }
  clear();
  document.addEventListener("visibilitychange", clear);
})();

/* Where the links do not fit in a row they are a list under one button, which
   says the page's name (style.css shows it only there). */
(function () {
  "use strict";
  var nav = document.querySelector(".tabs"), menu = document.createElement("button");
  function open(on) { menu.setAttribute("aria-expanded", String(on)); }
  menu.type = "button";
  menu.className = "btn menu";
  menu.textContent = nav.querySelector("[aria-current]").textContent;
  menu.setAttribute("aria-label", menu.textContent + ", all pages");
  open(false);
  nav.parentNode.insertBefore(menu, nav);
  // Anywhere else closes it, a link too: "back" may show this page as it was left.
  document.addEventListener("click", function (e) {
    var was = menu.getAttribute("aria-expanded") === "true";
    open(e.target === menu && !was);
    if (was && e.target.closest("#map")) e.stopPropagation();   // a tap that closes the menu checks no point
  }, true);
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || menu.getAttribute("aria-expanded") === "false") return;
    open(false);
    menu.focus();
  });
})();
