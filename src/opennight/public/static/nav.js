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
    show("member-link", p && p.member);
  });
  var token = null;
  try { token = localStorage.getItem("aurora-member-token"); } catch (e) {}
  if (!token) return Promise.resolve(null);
  return get("/api/member/me", { Accept: "application/json", Authorization: "Bearer " + token }).then(function (me) {
    show("admin-link", me && me.is_admin);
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
