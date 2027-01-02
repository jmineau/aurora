# The dashboard

Open `http://<host>:<port>/` on any server running OpenNight. The dashboard needs
no account and no configuration.

## What it shows

The map fills the window, with cards on it.

- The **visibility score** in cells of 0.25° (28 km). The list in the bottom bar
  shows each input on its own instead: the aurora, cloud, darkness, light
  pollution, moonlight, haze and elevation.
- The **Aurora** layer is the auroral oval, where the aurora is overhead, as a green
  glow that is denser where it is more likely: NOAA's OVATION map, whose own grid
  is 1° (111 km). **Show viewing area** adds, in blue, the best chance of aurora
  anywhere above the horizon of each place. That reaches hundreds of kilometres farther, because the aurora is
  about 110 km up and seen low in the sky from far away.
- **Cloud, hour by hour**: the Cloud layer is the total cloud cover of Environment
  Canada's 10 km weather model (RDPS), with a slider for the next 48 hours. The
  score uses other forecasts, so they can differ: NOAA's GFS for the map's cells,
  Open-Meteo for a checked point and for alerts.
- In the bottom bar, current **Kp** and how far toward the equator the oval
  reaches. The "?" beside Kp says what it is and names places that can see aurora
  at each value. From Kp 5 they are about as far from the magnetic poles as the examples
  of [NOAA's storm scale](https://www.swpc.noaa.gov/noaa-scales-explanation), which are
  all in the United States; below it they follow
  [NOAA's rule for the edge of the oval](https://www.swpc.noaa.gov/content/tips-viewing-aurora).
  Distance here is magnetic latitude (AACGM, 2026).
- At the top, **links to the other pages**: [meteor showers](meteors.md), the [sky chart](sky-chart.md), [comets](comets.md) while one is bright, the gallery where the host keeps
  photos, "My sky" (the [member page](alerts.md#changing-your-alerts)) where
  the host has turned it on and only at the address the host gave as
  `PUBLIC_BASE_URL`, and the admin page for the admin.
- A **full check at one point**: click the map, search for a place, or use your
  location, and a card opens. Each factor gets a bar, so you can see what limits
  the score. If you are signed in, the page opens with your own first place, unless you asked for another in this tab.
- **Live sky cameras** on a checked point's card: links to the nearest ones where it is
  night, up to three within 3,000 km. Aurora over a camera that far away may not be in
  sight from the point. They are other people's, in
  North America only, and the server does not know whether one is running.
- **Tonight, hour by hour** for a checked point: an outlook for the coming
  night from NOAA's 3-hourly Kp forecast and the hourly cloud forecast, with the
  best hour named and each hour's cloud in a strip under the scores. Times are
  on the checked place's clock, including minutes when a forecast falls between
  local hours. Scroll the chart sideways if the hours do not all fit.
  It is rougher than the live score (there is no forecast of
  the OVATION map, so a Kp-driven oval model stands in), and alerts never use
  it.
- **Best spots within 3 h** of a checked point: a finer grid (about 25 km) of the
  area within a three-hour drive, coloured by any layer. Each cell is scored at
  the place in it with the lowest horizon toward the pole, then the darkest
  sky, and the best cells are listed with coordinates, score and estimated
  drive time. The choice knows nothing about roads, lakes or access. The area
  is scored once, and the list says when, on the checked place's clock like the
  card's "Checked at": the map goes on updating every few
  minutes, so after half an hour the page takes the area's cells and the list
  away until you ask again.
- Light-pollution, elevation and terrain-horizon layers drawn from rasters
  (about 10 km per pixel), if the server has built them.
- A chart of Kp over the last three days with NOAA's three-day forecast, and
  "Next 27 days": NOAA's outlook of the highest Kp of each day. It rests on the
  sun's 27-day rotation and cannot foresee eruptions, so it is for picking trip
  dates. Nothing else on the site uses it.
- **Solar wind**: the north-south field (Bz) now and whether it helps the aurora, and
  "Last 6 hours" (or the "?"): charts of the
  field, the speed, the density and NOAA's estimate of the aurora's power in the north and the south, each with a
  line on how to read it. A field that points south feeds the aurora. The score does not use these numbers
  directly: NOAA's OVATION model, which it does use, already runs on them. The
  words beside them ("fast", "slightly south", "helps a little") are rules of thumb. NOAA's
  file of the power starts again at 00 UTC; the server keeps the hours before, but not
  through a restart.
- A line at the top while **NOAA has a geomagnetic storm watch** out, with its highest level,
  when it ends and the strongest hours of the Kp forecast, in your own time.
- "How to read this": a picture of the line of sight, what the score needs, and
  the data sources.
- **Photos** that members chose to share, on the map and in a gallery at
  `/gallery`, where the host keeps photos ([sharing one](alerts.md#a-photo-of-the-night)).
- A link to the dashboard or the gallery shows a card with a picture where it is
  shared. A self-hosted copy loads that picture from opennight.app.
- One dark theme, to be read at night. On a phone the cards are a sheet at the
  bottom, or on the left when the phone is on its side, and the links to the other
  pages are a list under a button.

## Things to know

- **It installs like an app.** "Install app" or "Add to Home screen" in a phone's
  browser menu gives it an icon and a window of its own. It still needs a connection.
- **The place you asked for last is kept for the other pages.** The map, the meteor
  showers and the sky chart open at it until you close the tab or the point's
  card. A place in the address comes first, and a member's own place last.
- **The Cloud layer comes from Environment Canada**, straight to your browser, which
  asks for it only while that layer is shown. When the service does not answer,
  the page shows the forecast the score uses, in the score's cells. The
  model covers North America and most of the northern hemisphere's high
  latitudes; elsewhere the layer is empty.
- **The map is built on demand.** The first visit after the server starts
  can answer "the map is being prepared" while it fetches the weather and scores
  every cell (a minute or two on a Raspberry Pi 4); the page retries by itself.
  After a restart the page shows the map the server had when it stopped, with
  "Updating the map…", if that one is under an hour old: the server writes it
  to `data/grid_kept.json` as it stops.
  The grid is then cached for 15 minutes, its cloud forecast for an hour and its
  aerosol forecast for six (up to a day while Open-Meteo does not answer, so the
  rest of the map still updates). After a quiet spell the page shows the last map with
  "Updating the map…" until the new one is ready.
- **A cell is 28 km wide.** Cloud, ground height and light pollution are its own,
  but a valley narrower than that shows only when you check the point. The
  viewing area is interpolated from cells of 1° (about 100 km), so it looks
  smoother and holds no finer detail. Darkness, moonlight and haze come from those
  large cells too, and their layers show them that way. A host's map of a much larger area shows the
  score in the large cells too.
- **The score is "now", not "tonight".** Away from the hourly outlook, every
  number is for the current moment, and it is zero wherever the sun is up.
- **Point, nearby and place searches have a budget** shared by everyone using
  the server, per minute and per day, and point and nearby searches also stop
  when the server has used most of its weather allowance for the day. A busy
  server may ask you to try again later.
- **Places are suggested as you type**, from the third letter. What you type goes
  through this server to [Photon](https://photon.komoot.io/), a free search on
  OpenStreetMap data with no promise that it is up; without it, press Enter to
  search by the full name.
- **A place can be a name, coordinates or a plus code.** Names go to
  [Nominatim](https://nominatim.org/), a search on OpenStreetMap data. It finds
  towns, parks and many street addresses, but nothing unless every word
  matches, so an address on a road that map lacks, or spells another way, is
  not found. When a text that begins with a house number is not found, the
  page sends it to the
  [US Census Bureau's address search](https://geocoding.geo.census.gov/) and
  lists the US addresses like it, to pick from. Such a spot is estimated from
  the range of house numbers along its stretch of road, so it can be some
  hundred metres off. For an exact spot use coordinates like `41.92,-112.71`, or the
  [plus code](https://maps.google.com/pluscodes/) that Google Maps shows for any
  spot: a full one like `85H9W7CR+22`, or a short one with its town as Maps
  writes it, `W7CR+22 Snowville, Utah`. A plus code is read as the middle of
  its cell, at most 14 m on a side. A short one is completed from the town,
  which must be the one Maps named: the search has to find that town within
  half a degree of the spot, or the code is read as one a degree away.
- **Until the server has a fitted calibration, the score is a relative index**,
  not a percentage chance. "How to read this" says which.

## How it is built

The dashboard is plain HTML, CSS and JavaScript in `src/opennight/public/static/`, with
Leaflet from a CDN and no build step. It reads the public endpoints under
`/api/public/` (listed in the [HTTP API](http-api.md#public-endpoints)), which
never touch the database, so a signed-out visitor's page cannot get subscriber
data. For a signed-in member it also asks for their own places, with their
sign-in. The page
is served with a Content-Security-Policy that allows no inline script. A
browser asks the server about the page and each file in `/static/` before it
reuses its copy, so an update shows on the next visit.
