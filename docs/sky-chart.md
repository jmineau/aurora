# The sky chart

Open `/sky` on any server running OpenNight, or "Sky chart" at the top of a page.
It draws the sky over a place for one night: the stars, the constellations,
the moon with its phase and the five planets the eye can see. It is a first
draft.

## What it shows

- **The sky as you see it looking up.** North is at the top and east on the
  left, the edge is the horizon and the middle is overhead.
- **A place and a night.** Search for a place, type `lat, lon` or use your
  location; the place is in the address as `#lat,lon`, as on the map, and
  [kept for the other pages](dashboard.md#things-to-know). The page
  opens at the present time, or once it is dark if it is still day (at the
  darkest time, in a night that never gets dark). Pick another night
  with the date, and move through it with the slider, in 15-minute steps from
  sunset to sunrise.
- **What that sky lets you see.** The page gives the faintest star the eye can
  see there at that time and about how many stars are in reach, and the same
  for a place without light pollution. Stars the sky is too bright for are
  drawn faint. "As from a dark place" draws the chart for the dark place.
- **Where aurora would show**: a green arc low toward the magnetic pole, with a
  link to the map, which says whether there is any. It is left out at high
  magnetic latitudes, where aurora can be anywhere in the sky.
- **Cloud** for the hour, from the map's outlook for the coming night. Other
  nights have none. The page asks for it only when it shows the coming night,
  and it counts against the server's budget for point lookups.
- **Names where there is room.** The moon and planets get theirs first, then
  the stars of magnitude 1.5 and brighter, then the constellations, the
  brightest first. A name that would cover another is left out, so a small
  screen shows fewer. Tap a star or a planet for its name.
- **A list** under "Up at this time": the moon and each planet that is up,
  with how high and in which direction. "Bright stars" opens to those of
  magnitude 1.5 and brighter that this sky shows, "Constellations" to all that
  are up, also those without a name on the chart. The other stars are on the
  chart only.

## How good it is

| What | How it is worked out | Error |
|---|---|---|
| Stars | The stars this sky shows, of the about 8,500 to magnitude 6.5 in the Bright Star Catalogue (5th edition), turned from 2000 to the date. The 184 brightest and those the figures join, 432 together, stay on the chart, dim, when the sky is too bright for them | Proper motion since 2000 is left out |
| Planets | [JPL's approximate elements](https://ssd.jpl.nasa.gov/planets/approx_pos.html) for 1800 to 2050 | Within 0.15° of JPL Horizons on four test dates from 1990 to 2045 |
| Moon and sun | The series in `astral`, with the moon's parallax | Within 0.03° of JPL Horizons on the same dates |
| Height above the horizon | No refraction | The air lifts a body on the horizon by about 0.6°, so things rise a few minutes before the chart says |
| Planet brightness | Mallama and Hilton (2018) | Within 0.1 magnitude of JPL Horizons; Saturn's rings are left out, so it reads up to about 1 magnitude too faint |

The chart is for the naked eye. Dates outside 1800 to 2050 are refused,
because the planet elements were fitted to those years.

## The faintest star

The model is the one the [meteor page](meteors.md) uses
(`src/opennight/public/limiting_magnitude.py`). The two pages work out the
height of the sun and the moon with different code: the meteor page lifts the
sun by refraction, and the chart lowers the moon by its parallax. So they
agree to about 0.1 magnitudes, except in the minutes the moon is within a
degree of the horizon (up to about 0.8 apart: one page has it up, the other
not) and with the sun within 5° of the horizon (about 0.3).

1. The light pollution map gives a Bortle class, and the table that made the
   map gives the brightness of the moonless sky overhead for it (22.0
   mag/arcsec² for class 1, 17.5 for class 9). Without the map the server
   assumes class 4 and the page says so.
2. Moonlight is added with the model of Krisciunas and Schaefer (1991, PASP
   103, 1033), for the sky overhead, with 0.2 magnitudes of extinction per air
   mass. The authors give its error as 8 to 23 %.
3. Twilight is added as Patat and others (2006, A&A 455, 385) measured it
   overhead with the sun 5° to 15° below the horizon, less its own night
   level: it adds nothing once the sun is 16° down. The measurements are from
   a site 2,600 m up. With the sun higher than 5° down the fit is used beyond
   them, so the limit in civil twilight is a rough guide. With the sun up the
   number means nothing, and the page does not show it.
4. The summed brightness becomes the faintest star with Crumey's
   approximations (2014, MNRAS 442, 2600), for an observer who reaches
   magnitude 6.5 under a natural sky of 22.0 mag/arcsec²: 5.3 at 18.5
   mag/arcsec², 6.3 at 21.5. That is the observer a meteor shower's rate is
   defined for, and 0.27 magnitudes more than Crumey's typical one, inside
   the range he gives for people. The approximations were fitted to skies of
   18 to 22 mag/arcsec². A city sky and a bright moon are outside that, and
   so is twilight from the sun 10° down, where twilight alone is brighter
   than 18: the limit is an extrapolation there.

It is one number for the whole sky. Near the moon, near the horizon and
through haze or thin cloud you see less. The moon counts in full from the
moment it rises, so the limit jumps then.

The number of stars in reach is half of the stars that bright in the Bright
Star Catalogue. The catalogue ends near magnitude 6.5, so the count stops at
about 4,300.

## How it is built

`GET /api/public/sky` ([HTTP API](http-api.md#public-endpoints)) works out
the night on the server, in `src/opennight/public/sky.py`. The page places the
stars of `static/sky_stars.json` itself with the sidereal time of each step.
Nothing is fetched from another service except the cloud, which is the
map's own outlook.

`data/build_sky_stars.py` wrote the star table from two saved web pages and
downloads nothing. The constellation figures are this project's own, written
in that script as chains of Bayer letters.

Sources: Bright Star Catalogue, 5th revised edition (Hoffleit and Warren
1991), through VizieR (CDS, Strasbourg), which states no licence for it; star
names from the IAU Catalog of Star Names (IAU WGSN, CC BY); planet elements
from JPL Solar System Dynamics.
