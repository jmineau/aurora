# The visibility model

The score answers one question: **if you go outside now and look toward the
pole, how likely are you to see the aurora?** Seeing it takes two things: the
aurora has to be there, and the sky between you and it has to let you see it.
The model keeps those apart:

$$
P(\text{see}) = P(\text{aurora present}) \times P(\text{visible} \mid \text{present})
$$

$$
P(\text{present}) = f_\text{ovation}^{\,w} \cdot f_\text{kp}^{\,w}
\qquad
P(\text{visible} \mid \text{present}) = f_\text{dark} \prod_i f_i^{\,w_i}
$$

and the score is $100 \times P(\text{see})$. Each factor $f$ is a number in
$[0, 1]$, most of them a transmittance, and each is raised to a weight $w$ set
in [configuration](configuration.md#model). Until the model is
[calibrated](calibration.md), the score is a relative index built from these
hand-set weights, not a measured probability.

## The factors

| Factor | Source | Conversion | Meaning |
|---|---|---|---|
| $f_\text{dark}$ | Sun position (`astral`, local) | 0 with the sun up, 1 below −18°, linear between | Hard gate, never weighted: no score in daylight |
| $f_\text{ovation}$ | NOAA SWPC OVATION Prime | $p/100$ | Probability that aurora is present where you can see it (see [Viewing geometry](#viewing-geometry)) |
| $f_\text{kp}$ | NOAA SWPC's running estimate of the 3-hour Kp (see [Kp](#kp)) | $0.1 + 0.9\,\mathrm{Kp}/5$, capped at 1 | Geomagnetic activity: brighter, more equatorward aurora |
| $f_\text{cloud}$ | Open-Meteo forecast, low/mid/high layers | $1 - \text{cover}/100$ | Cloud transmission along the sight line (see [Clouds](#clouds)) |
| $f_\text{aod}$ | CAMS aerosol optical depth via Open-Meteo | $e^{-2\tau}$ | Haze and smoke, Beer–Lambert at airmass ≈ 2 (30° up) |
| $f_\text{pwv}$ | Open-Meteo total column water vapour | $e^{-\text{pwv}/40\,\text{mm}}$ | A humidity proxy for haze and thin cloud. Water vapour does not absorb at the auroral lines, so its weight is small |
| $f_\text{elev}$ | Open-Meteo elevation | $0.5 + 0.5(1 - e^{-z/1500\,\text{m}})$ | Higher sites sit above more of the haze and low cloud |
| $f_\text{moon}$ | Moon phase and altitude (`astral`, local) | $1 - 0.8\,m$, with $m$ = illuminated fraction × sin(altitude) | Moonlight brightens the sky background; 0 when the moon is down |
| $f_\text{lp}$ | NASA night lights, spread into sky glow → Bortle class $B$ | $(10 - B)/9$, at least 0.05 | Light pollution (see [Light pollution](#light-pollution)) |
| $f_\text{horiz}$ | Open-Meteo elevation toward the pole | $1 - h/20°$ | Terrain blocking the poleward sky. Weight 0 by default, because the horizon already acts in the viewing geometry |

Elevation and horizon do not change, so they are fetched once per place and
stored. The Bortle class is read from a local raster. Everything else is
fetched every cycle (cloud and aerosol from an hourly forecast kept for an
hour).

## Kp

Kp belongs to a 3-hour block of UTC (00–03, 03–06 and so on): it measures the
largest disturbance within the block. NOAA's one-minute feed gives the estimate
for the block under way, which starts near zero at each block change and
mostly rises until the next. Early in a block it is a lower bound, not a calm
sky.

The Kp used is the higher of the last finished block's final estimate and the
current block's (the mean of its last 15 minutes). A storm that starts counts
at once. The cost is at the other end: a block's Kp is kept for three hours
after the block, so a disturbance early in one counts for nearly six hours.
OVATION, cloud and darkness still follow the sky in that time. A reconstructed past night
takes the higher of the archived Kp of its block and of the block before, so
both mean the same to the fit.

## Light pollution

What hides a faint aurora is the brightness of the sky, not the light on the
ground where you stand: a dark field 20 km from a city is still under that
city's glow. The raster (`data/download_bortle.py`) is therefore built in three
steps from NASA's 2016 night-lights image, 0.1° a cell:

1. **Light leaving each cell.** The image is a picture, not a radiance
   product, so radiance is taken as (pixel / 255)^1.5, times the cell's area.
2. **Sky glow.** Each cell brightens the zenith sky around it in proportion to
   distance^−2.5 (Walker's law, measured out to about 100 km from cities),
   softened inside 5 km and cut off at 250 km. One constant sets the scale:
   central Salt Lake City reads 18.0 mag/arcsec².
3. **Bortle class.** The glow is added to a natural sky of 22.0 mag/arcsec²
   and the total read against approximate zenith brightness for each class.

A cell of this raster is a pixel of NASA's image: it begins at a multiple of
0.1°, and its centre is half a cell on. Sky glow is a smooth field, so a place
reads it between the centres of the four cells around it, by distance. The
public pages round a place to 0.1° first, which is where four cells meet: they
get the mean of the four.

The exponent, the scale and the class boundaries are set by hand and
spot-checked at about twenty places in the western US, not fitted or compared
with a measured atlas. Terrain does not shade the glow. It is
the brightness overhead, while the aurora is watched low toward the pole, where
a city in that direction matters more than one behind you.

## Viewing geometry

The aurora glows at about 100–400 km altitude, so it is visible from hundreds of
kilometres away, low on the poleward horizon. A viewer in Washington State
during a storm sees an oval that is physically over northern British Columbia.
Sampling OVATION directly overhead therefore badly under-predicts what
mid-latitude viewers see.

So the model walks **poleward** from the observer (toward the geomagnetic pole,
since the oval is organised around it) and, for live OVATION scoring,
**equatorward** as well (180° opposite), so an observer inside the polar cap or
poleward of a storm-shifted oval still sees it. The emission height
(`AURORA_EMISSION_KM`, 110 km by default for the green line) determines how far
out to sample and how high in the sky the aurora at each point appears. A higher
layer is visible farther away. Points below the terrain horizon are dropped
(on the equatorward profile the horizon is taken as flat 0°, since terrain is
only fetched toward the pole). Each remaining point's OVATION probability is
scaled by clear-air extinction on its sight line, relative to a sight line 10°
up:

$$
\exp\!\big(-0.12\,[X(\text{elev}) - X(10°)]\big)
$$

where $X$ is the relative airmass (Kasten & Young 1989) and 0.12 is the
clear-air optical depth at 557.7 nm (Rayleigh plus ozone). That leaves 57 % at
5° and 9 % at 1°: an arc on the very horizon is there, but too dim to count
for much. The best point wins, and its value is $f_\text{ovation}$.

Approximations: a centred dipole instead of corrected geomagnetic coordinates,
a spherical Earth, the observer at sea level, the green line only, and no limb
brightening of the emitting layer (which partly offsets the extinction).

## Clouds

Cloud layers are not equally opaque: low and mid decks block the aurora, cirrus
only dims it. Each layer's cloudy fraction transmits $e^{-\tau m}$, with
$\tau$ = 10 (low), 4 (mid) and 0.4 (high) and $m$ the slant airmass toward the
aurora (at most 4). Layers overlap at random:

$$
T = \prod_\ell \big[1 - c_\ell\,(1 - e^{-\tau_\ell m})\big]
$$

This is computed for the sky overhead and for the sky toward the pole, then
blended by where the aurora appears: weight $\sin(\text{elev})$ on the overhead
value, the rest on the poleward one. When the visible aurora lies toward the
equator instead, overhead cloud stands in for the horizon sample (the second
cloud point is only fetched poleward). The result, as an "effective opaque
cover", is what $f_\text{cloud}$ uses. The alert text still reports plain
overhead cloud cover, because that is what people recognise.

## Kp and OVATION overlap

OVATION is driven by the same solar wind that drives Kp, so multiplying both
counts the geomagnetic driver twice. The hand model keeps Kp's weight at 0.5,
and the calibration fit is free to shrink it further or drop it.

## Why a product

Taking logs turns the score into a linear model:

$$
\log(\text{score}/100) = \log f_\text{dark} + \sum_i w_i \log f_i
$$

So the weights are coefficients of a linear model in the log-transmittances,
and they can be fitted from observations by logistic regression instead of set
by hand. That is what [calibration](calibration.md) does.

## What it does not do (yet)

- **It is a nowcast.** Alerts use conditions now, and only where it is dark
  now. The dashboard's hourly outlook for tonight is the one forecast, and it
  stands in a Kp-driven oval model for OVATION.
- [Worth the drive](alerts.md#worth-the-drive) knows roads but not land
  access or closures, and the dashboard's best spots still use straight-line
  drive estimates.
- The full list of known limitations and planned physics is the
  [roadmap](roadmap.md).
