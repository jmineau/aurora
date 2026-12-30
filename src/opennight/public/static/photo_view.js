/* Shows the photos members share: for dashboard.js and gallery.js. */
function coord(lat, lon) {
  return Math.abs(lat).toFixed(1) + "°" + (lat >= 0 ? "N" : "S") + ", " +
         Math.abs(lon).toFixed(1) + "°" + (lon >= 0 ? "E" : "W");
}
// The time at the place, not the visitor's. A browser may not know a new zone's name.
function photoTime(p, opts) {
  var d = new Date(p.observed_at);
  try { return d.toLocaleString([], Object.assign({ timeZone: p.timezone || undefined }, opts)); }
  catch (e) { return d.toLocaleString([], Object.assign({ timeZone: "UTC" }, opts)) + " UTC"; }
}
// The member page's words for what was seen (observations.js).
var SAW = ["Saw nothing", "Only the camera saw it", "Faint, by eye", "Plain glow, easy to see", "Rays, pillars or movement"];
function photoCaption(p) {
  // As on the member page: a Y reply has no strength and counts as faint.
  var step = !p.saw_aurora ? (p.intensity === 1 ? 1 : 0) : (p.intensity || 1) + 1;
  return photoTime(p, { dateStyle: "medium", timeStyle: "short" }) +
    ", near " + coord(p.lat, p.lon) + ". " + SAW[step] + (p.kp === null ? "." : ". Kp " + p.kp.toFixed(1) + ".");
}
// Fill `grid` with small pictures; `open` gets the photo that was pressed.
function photoThumbs(grid, photos, open) {
  grid.textContent = "";
  photos.forEach(function (p) {
    var button = grid.appendChild(document.createElement("button"));
    button.type = "button";
    button.className = "photo-thumb";
    var img = button.appendChild(document.createElement("img"));
    img.loading = "lazy";
    img.alt = "Photo of the sky. " + photoCaption(p);
    img.src = "/api/public/photos/" + p.name + "_s.jpg";
    // The large grid of the gallery shows it (style.css).
    var note = button.appendChild(document.createElement("span"));
    note.setAttribute("aria-hidden", "true");  // the picture's alt says it
    note.textContent = photoTime(p, { month: "short", day: "numeric", year: "numeric" }) + ", near " + coord(p.lat, p.lon);
    button.addEventListener("click", function () { open(p); });
  });
}
// A click on the dimmed page around a pop-up closes it. A click on the pop-up's
// own padding also has the pop-up as its target, hence the edges.
function closeOutside(e) {
  var r = this.getBoundingClientRect();
  if (e.target === this && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) this.close();
}
// Put one photo in the page's #photo-big, with its caption.
function showPhoto(p) {
  var big = document.getElementById("photo-big");
  // Emptied first: the last picture must not stand under the new caption.
  big.removeAttribute("src");
  big.src = "/api/public/photos/" + p.name + ".jpg";
  document.getElementById("photo-caption").textContent = photoCaption(p);
}
