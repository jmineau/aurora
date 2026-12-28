# The dashboard

Open `http://<host>:<port>/` on any server running aurora. The dashboard needs
no account and no configuration.

## What it shows

- A map of the **visibility score** on a coarse grid, with the **auroral oval**
  (NOAA OVATION) drawn over it. Switchable layers show each input on its own:
  the aurora in view, cloud, darkness, light pollution, moonlight, haze and
  elevation.
- Current **Kp**, how far toward the equator the oval reaches, and whether the
  model is calibrated.
- A **"My alerts" link** to the [member page](alerts.md#changing-your-alerts),
  where the host has turned it on and only at the address the host gave as
  `PUBLIC_BASE_URL`.
- A **full check at one point**: click the map, search for a place, or use your
  location. Each factor gets a bar, so you can see what limits the score.
- **Tonight, hour by hour** for a checked point: an outlook for the coming
  night from NOAA's 3-hourly Kp forecast and the hourly cloud forecast, with the
  best hour named. It is rougher than the live score (there is no forecast of
  the OVATION map, so a Kp-driven oval model stands in), and alerts never use
  it.
- **Best spots within 3 h** of a checked point: a finer grid (about 25 km) of the
  area within a three-hour drive, coloured by any layer. Each cell is scored at
  the place in it with the lowest horizon toward the pole, then the darkest
  sky, and the best cells are listed with coordinates, score and estimated
  drive time. The choice knows nothing about roads, lakes or access.
- Light-pollution, elevation and terrain-horizon layers drawn from rasters
  (about 10 km per pixel), if the server has built them.
- A chart of Kp over the last three days with NOAA's three-day forecast.
- **Photos** that members chose to share, on the map and in a gallery at
  `/gallery`, where the host keeps photos ([sharing one](alerts.md#a-photo-of-the-night)).
- One dark theme, to be read at night; it works on a phone.

## Things to know

- **The map is built on demand.** The first visit after the server restarts
  answers "the map is being prepared" for about a minute while it fetches the
  weather for every cell; the page retries by itself. The grid is then cached
  for 15 minutes, and its cloud and aerosol forecast for six hours.
- **The score is "now", not "tonight".** Away from the hourly outlook, every
  number is for the current moment, and it is zero wherever the sun is up.
- **Point, nearby and place searches have a budget** shared by everyone using
  the server, per minute and per day, so a busy server may ask you to try
  again later.
- **Until the server has a fitted calibration, the score is a relative index**,
  not a percentage chance. The header says which.

## How it is built

The dashboard is plain HTML, CSS and JavaScript in `src/aurora/public/static/`, with
Leaflet from a CDN and no build step. It reads only the public endpoints under
`/api/public/` (listed in the [HTTP API](http-api.md#public-endpoints)), which
never touch the database, so no subscriber data can reach the page. The page
is served with a Content-Security-Policy that allows no inline script. A
browser asks the server about the page and each file in `/static/` before it
reuses its copy, so an update shows on the next visit.
