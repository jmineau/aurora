/* The gallery: every photo members share, newest first. */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  fetch("/api/public/photos?days=0", { headers: { Accept: "application/json" } }).then(function (r) {
    if (r.status === 404) throw new Error("This server shows no photos.");
    if (!r.ok) throw new Error("The photos did not load (HTTP " + r.status + ").");
    return r.json();
  }).then(function (photos) {
    $("message").textContent = photos.length ? "" : "No photos yet.";
    photoThumbs($("photos-grid"), photos, function (p) {
      showPhoto(p);
      $("photo").showModal();
    });
  }).catch(function (e) { $("message").textContent = e.message; });
  // A click on the dimmed page around the pop-up closes it. A click on the pop-up's
  // own padding also has the pop-up as its target, hence the edges.
  $("photo").addEventListener("click", function (e) {
    var r = this.getBoundingClientRect();
    if (e.target === this && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) this.close();
  });
})();
