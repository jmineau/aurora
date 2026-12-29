/* The sky chart's arithmetic, apart from the page so that it can be tested.
   altaz and ofDate are the same formulas as in public/sky.py: change both. */
var skyMath = (function () {
  "use strict";
  var RAD = Math.PI / 180;

  // Altitude and azimuth (from north through east) in degrees.  lst is the
  // local sidereal time in degrees.  No refraction.
  function altaz(ra, dec, lat, lst) {
    var h = (lst - ra) * RAD, d = dec * RAD, p = lat * RAD;
    var sinAlt = Math.sin(p) * Math.sin(d) + Math.cos(p) * Math.cos(d) * Math.cos(h);
    var az = Math.atan2(-Math.cos(d) * Math.sin(h),
      Math.sin(d) * Math.cos(p) - Math.cos(d) * Math.cos(h) * Math.sin(p));
    return [Math.asin(Math.max(-1, Math.min(1, sinAlt))) / RAD, (az / RAD + 360) % 360];
  }

  // Turn a direction (degrees) by a 3x3 rotation: J2000 to the date.
  function ofDate(ra, dec, m) {
    var a = ra * RAD, d = dec * RAD;
    var v = [Math.cos(d) * Math.cos(a), Math.cos(d) * Math.sin(a), Math.sin(d)];
    var x = m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2];
    var y = m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2];
    var z = m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2];
    return [(Math.atan2(y, x) / RAD + 360) % 360, Math.asin(Math.max(-1, Math.min(1, z))) / RAD];
  }

  // Where a point of the sky goes on a chart of radius r seen looking up:
  // overhead in the middle, the horizon on the edge, north up, east on the left.
  function xy(alt, az, r) {
    var d = (90 - alt) / 90 * r;
    return [-d * Math.sin(az * RAD), -d * Math.cos(az * RAD)];
  }

  // The lit part of a moon of radius r whose lit fraction is `lit`, with the
  // sun to the right: half the edge, then the line between light and dark.
  function moonPath(lit, r) {
    var rx = Math.abs(1 - 2 * lit) * r;
    return "M0 " + -r + "A" + r + " " + r + " 0 0 1 0 " + r +
      "A" + rx.toFixed(2) + " " + r + " 0 0 " + (lit < 0.5 ? 0 : 1) + " 0 " + -r + "Z";
  }

  var POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
  function compass(az) { return POINTS[Math.round(az / 22.5) % 16]; }

  return { altaz: altaz, ofDate: ofDate, xy: xy, moonPath: moonPath, compass: compass };
})();
if (typeof module !== "undefined") module.exports = skyMath;
