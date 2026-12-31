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

  // Which way the sun is from a point of the chart, in degrees clockwise from
  // the chart's x axis: the way the moon's lit side faces.  It follows the
  // great circle to the sun, a step of one degree, since a straight line on
  // the chart to a sun below the horizon can point the other way.
  function sunward(alt, az, sunAlt, sunAz, r) {
    function unit(al, a) {
      var c = Math.cos(al * RAD);
      return [c * Math.sin(a * RAD), c * Math.cos(a * RAD), Math.sin(al * RAD)];
    }
    var m = unit(alt, az), s = unit(sunAlt, sunAz);
    var dot = m[0] * s[0] + m[1] * s[1] + m[2] * s[2];
    var t = [s[0] - dot * m[0], s[1] - dot * m[1], s[2] - dot * m[2]];
    var n = Math.sqrt(t[0] * t[0] + t[1] * t[1] + t[2] * t[2]) || 1;
    var c = Math.cos(RAD), k = Math.sin(RAD) / n;
    var p = [c * m[0] + k * t[0], c * m[1] + k * t[1], c * m[2] + k * t[2]];
    var from = xy(alt, az, r);
    var to = xy(Math.asin(Math.max(-1, Math.min(1, p[2]))) / RAD, Math.atan2(p[0], p[1]) / RAD, r);
    return Math.atan2(to[1] - from[1], to[0] - from[0]) / RAD;
  }

  // The steps the slider covers: the longest time the sun is down, and a step
  // each side.  null when the sun does not set.
  function nightRange(steps) {
    var best = null, from = null;
    for (var i = 0; i <= steps.length; i++) {
      var down = i < steps.length && steps[i].sun_alt < 0;
      if (down && from === null) from = i;
      if (!down && from !== null) {
        if (!best || i - from > best[1] - best[0] + 1) best = [from, i - 1];
        from = null;
      }
    }
    return best ? [Math.max(0, best[0] - 1), Math.min(steps.length - 1, best[1] + 1)] : null;
  }

  // The step a chart opens at, given the present one: that one unless the sun is
  // up, then the first after it that is dark, or the darkest where none is.
  function opening(steps, i, last) {
    if (steps[i].sun_alt < 0) return i;
    var best = i;
    for (var j = i; j <= last; j++) {
      if (steps[j].sun_alt <= -12) return j;
      if (steps[j].sun_alt < steps[best].sun_alt) best = j;
    }
    return best;
  }

  var POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
  function compass(az) { return POINTS[Math.round(az / 22.5) % 16]; }

  // Where each label goes, or null where it does not fit.  A label is
  // { x, y, w, h, gap }: beside a dot at x, y (to the right, or else left,
  // below or above it, `gap` from its middle) or, without a gap, on that point
  // or a little off it.  The first labels in the list choose first.  A
  // box is [middle x, middle y, width, height]; `taken` are the boxes to keep
  // clear, and nothing goes further than `edge` from the middle of the chart.
  function placeLabels(labels, taken, edge) {
    var boxes = taken.slice();
    return labels.map(function (l) {
      var side = l.gap + l.w / 2, line = l.gap + l.h / 2;
      var tries = l.gap ? [[side, 0], [-side, 0], [0, line], [0, -line]] : [[0, 0], [0, l.h], [0, -l.h], [0.6 * l.w, 0], [-0.6 * l.w, 0]];
      for (var i = 0; i < tries.length; i++) {
        var box = [l.x + tries[i][0], l.y + tries[i][1], l.w, l.h];
        var fits = Math.abs(box[0]) + l.w / 2 <= edge && Math.abs(box[1]) + l.h / 2 <= edge &&
          boxes.every(function (b) {
            return Math.abs(b[0] - box[0]) >= (b[2] + box[2]) / 2 || Math.abs(b[1] - box[1]) >= (b[3] + box[3]) / 2;
          });
        if (fits) { boxes.push(box); return [box[0], box[1]]; }
      }
      return null;
    });
  }

  return {
    altaz: altaz, ofDate: ofDate, xy: xy, moonPath: moonPath, sunward: sunward,
    nightRange: nightRange, opening: opening, compass: compass, placeLabels: placeLabels
  };
})();
if (typeof module !== "undefined") module.exports = skyMath;
