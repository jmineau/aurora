# Comets

`/comets` shows, for a place you pick, whether a bright comet can be seen on the
coming nights: when to look, where, and whether you need binoculars. Search for a
place, use your location, or open `/comets#41.7,-111.8`. It opens at the place you
last asked for on another page, else at a signed-in member's first place.

Most of the time no comet is bright enough to look for. The link to this page
shows in the menu only while one is expected to be brighter than magnitude 7 and
at least 11° from the sun in the sky. Without one the page names the brightest
comet and says about how many times too faint it should be, or that it is too
close to the sun, and nothing more. The host, signed in as the admin, always has
the link and sees a preview of the page under that answer, filled in for the
brightest comet.

A smaller magnitude is brighter. The faintest stars a dark sky shows are about
magnitude 6.5, and a comet has to do better than a star.

## What it shows

For each bright comet, at most three:

- **The answer** for the first night it can be looked for: by eye, binoculars
  needed, or too faint for binoculars, with the time and direction to look and
  its height above the horizon.
- **Expected brightness**, what a comet there would need to show by eye from
  your place and under a dark sky, the moon and the cloud forecast, all at the
  best time.
- **Where to look**: the comet's way across the dark part of that night over
  your horizon, with the best time marked. The tail is drawn pointing away
  from the sun; its length means nothing.
- **The coming nights**: five nights with the best time, the comet's height
  then, its expected brightness, the moon, the cloud and the answer. A night
  with 70% opaque cloud or more at the best time is marked cloudy. The cloud
  is counted on the slant toward the comet, as for the aurora: an overcast
  sheet of thin high cloud hides a third of the light overhead and most of it
  near the horizon.
- **How bright it should be**: the expected magnitude from 30 days ago to 60
  days ahead, with what it takes to show by eye here and under a dark sky.

Times are in the place's own clock.

## The model

**Where the comet is.** JPL's Small-Body Database gives each comet's orbit:
its perihelion distance and date, eccentricity and the three angles of the
orbit's plane. The comet is moved along that conic around the sun alone, and
its direction from the Earth's centre is turned into height and direction with
the [sky chart](sky-chart.md)'s formulas. No planet pulls on the comet and the
time its light takes is not counted. For C/2023 A3 (Tsuchinshan-ATLAS) in
October 2024, five months after the date its orbit was fitted for, this is
within 0.02° of JPL Horizons. For a comet that returns, the time of perihelion
can be off by a day when the orbit is some years old, and an orbit older than
20 years is not used.

**How bright it should be.** JPL's total magnitude is

```
m = M1 + 5 log10(Δ) + K1 log10(r)
```

with Δ the distance from the Earth and r the distance from the sun in au. M1
and K1 are fitted to how that comet behaved while it was observed. It is a
forecast of the whole coma's light: comets often turn out a magnitude or more
brighter or fainter.

**What your sky needs.** For every 15 minutes of a night with the sun at least
6° below the horizon and the comet at least 5° above it:

```
needed = LM − 0.2 · (X − 1) − 1
```

- LM is the faintest star the sky shows at the zenith, from the summed
  brightness of sky glow, moonlight and twilight: the same as for the
  [meteors](meteors.md) and the sky chart.
- X is the air the comet's light crosses, in zenith thicknesses, and 0.2
  magnitudes a thickness is the same model's extinction.
- The last magnitude is for the comet being a fuzzy patch and not a point.
  **It is an assumption**, with no measurement behind it.

The comet shows **by eye** when it is at least as bright as `needed`, and in
**binoculars** when it is within 4.3 magnitudes of that: a 50 mm lens gathers
51 times the light of a 7 mm pupil, and 2.5 log10(51) = 4.3. The **best time**
of a night is when the comet's brightness beats `needed` by the most.

## What it cannot tell you

- **The brightness is JPL's forecast, not what observers report.** For
  C/2023 A3 in mid-October 2024 the formula gives magnitude 6, binoculars from
  a city, while people saw it easily by eye. A comet whose forecast stays
  fainter than 7 would not bring up the link however bright it turns out.
  Light scattered forward by its dust when a comet is between us and the sun
  is not counted either.
- **The glow toward the sun.** The sky's brightness is one number for the whole
  sky, the one overhead. A comet low in the dusk or dawn sits in the brightest
  part of it, so it is harder than the page says. Most comets are looked for
  there, so this moves the answer more than the assumed magnitude for the
  fuzzy patch does.
- **Your horizon.** Hills, trees, buildings, haze and smoke are not counted.
- **The tail.** Its length and brightness cannot be told from an orbit.
- **Cloud** is forecast about three days ahead. Further nights assume a clear
  sky.
- **A new comet** shows up once JPL has an orbit and a magnitude for it. The
  server asks once a day, and uses its copy for up to 30 days when JPL does
  not answer. The copy is in memory: a restarted server asks again, and has
  no comets until JPL answers.

## Sources

- Orbits, M1 and K1: NASA/JPL Small-Body Database Query API,
  <https://ssd-api.jpl.nasa.gov/doc/sbdb_query.html>. The magnitude formula is
  the one JPL Horizons prints with its ephemerides.
- Positions checked against JPL Horizons, <https://ssd.jpl.nasa.gov/horizons/>.
- Faintest star, moonlight and twilight: as for the [meteors](meteors.md) and
  the [sky chart](sky-chart.md).
- Cloud: Open-Meteo.
