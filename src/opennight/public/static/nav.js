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
