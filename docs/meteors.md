# Meteor showers

`/meteors` shows, for a place you pick, how many meteors you can expect to see:
tonight hour by hour, and in the best hour around the next peak of each of the
year's main showers. Search for a place, use your location, or open
`/meteors#41.7,-111.8`. It opens at the place you last asked for on another page, else at a signed-in member's first place.

The "Perfect sky" number of a shower is its **ZHR**, the zenithal hourly rate: what an
ideal observer would count under a perfectly clear sky that shows stars to
magnitude 6.5, with the shower's radiant overhead. Nobody watches under those
conditions. The page shows the ZHR next to what the place allows ("Your sky"), and
names what takes the most away.

## What it shows

- **Tonight**: a chart with three rows over the same hours. The expected
  meteors an hour from all active showers, as bars, with the best hour's number
  on its bar; the height of the main shower's radiant and of the moon, from the
  horizon to overhead; and the cloud cover forecast. Twilight is shaded behind
  all three. A table under the chart has the same numbers. The heading has the
  date of the night's evening, after midnight too, and a tab you come back to
  after an hour works the night out again; if that gets no answer, what was
  shown stays.
- **The year's showers**: a list in the order of their next peaks. Each line has
  the best hour within a day of the peak, the rate in that hour next to the ZHR,
  and what holds it down most. All the bars have one scale, so the showers can
  be compared, and the highest rate, if it is at least 1, is marked "Best here". A line opens for the
  rest: its activity dates, the peak at
  the place's clock, where the radiant stands in the best hour, the moon, and a factor for each thing that lowers the rate. For
  a shower that is active, tonight's best hour too. The Southern Delta
  Aquariids, the Orionids and the Taurids show only the date of their peak,
  because the calendar gives no hour for them.

It says so when a shower cannot be seen from the place (the radiant never
rises), when it does not get dark enough around the peak, and when there is no
cloud forecast for a night (the forecast reaches about three days; further
ahead the rate assumes a clear sky). When the forecast ends in the middle of
the nights around a peak, the best hour is picked as if the hours past its end
had the average cloud of those before, so that an unknown night does not beat a
cloudy one by counting as clear.

## The model

```text
rate = ZHR(t) × sin(radiant altitude) × r^(LM − 6.5) × (1 − cloud cover)
```

This is the usual visual-observing relation, read the other way: observers
turn their counts into a ZHR with it.

| Term | How it is computed | Source |
|---|---|---|
| Peak time | The peak is a solar longitude (equinox J2000.0), so the date and hour are solved for each year. Checked against the times the IMO calendar gives for 2026: within 20 minutes | IMO calendar |
| `ZHR(t)` | `ZHR · 10^(−B·|λ − λmax|)`, with one or two components per shower and separate slopes before and after the peak | Jenniskens (1994), A&A 287, 990, scaled to the IMO peak |
| Radiant altitude | From the radiant's position at the peak and the sidereal time. Below the horizon the rate is 0 | IMO working list |
| `r` | The shower's population index: the ratio of meteor numbers from one magnitude to the next | IMO working list |
| `LM` | The faintest star visible at the zenith. The sky's brightness is the sum of three lights: the sky glow of the place, moonlight and twilight. That brightness gives the limiting magnitude | below |
| Cloud | The effective opaque cover of the hour, straight up, from the forecast the aurora check uses and with its [cloud layers](scoring-model.md): low and mid cloud block, an overcast of cirrus counts as a third | Open-Meteo |

The sky's brightness:

- **Sky glow** is the Bortle class from the [light-pollution raster](scoring-model.md),
  turned back into the zenith brightness (mag/arcsec²) the raster was built from.
  Without the raster every place is class 4.
- **Moonlight** is the model of Krisciunas & Schaefer (1991, PASP 103, 1033)
  for the zenith, from the moon's phase and altitude, with an extinction of
  0.2 magnitudes per airmass.
- **Twilight** is the zenith brightness measured by Patat and others (2006,
  A&A 455, 385) for the sun 5° to 15° below the horizon, less its own night
  level. With the sun higher than 6° below the horizon no meteors are counted.
- **Limiting magnitude** from brightness is Crumey's (2014, MNRAS 442, 2600)
  pair of straight-line approximations, his equations 90 and 91. The observer
  factor is set to 1.56 so that a natural sky (22.0 mag/arcsec²) gives 6.5, the
  magnitude ZHR is defined for; Crumey gives 1.4 to 2.4 for people.

The [sky chart](sky-chart.md) takes its faintest star from the same model
(`src/opennight/public/limiting_magnitude.py`). The two pages work out the
height of the sun and the moon with different code, so they agree to about 0.1
magnitudes, except in the minutes the moon is within a degree of the horizon
(up to about 0.8 apart: one page has it up, the other not) and with the sun
within 5° of the horizon (about 0.3).

The showers are the Quadrantids, Lyrids, Eta Aquariids, Southern Delta
Aquariids, Perseids, Orionids, Southern and Northern Taurids, Leonids, Geminids
and Ursids, with the values of the International Meteor Organization's
[2026 Meteor Shower Calendar](https://www.imo.net/files/meteor-shower/cal2026.pdf)
(table 5, the working list of visual meteor showers).

## How far to trust it

The numbers are rounded on the page because they are estimates.

- A ZHR is an average of past years. The Quadrantids, Lyrids, Orionids and
  Leonids vary from year to year, and a peak can come hours early or late.
  For the Quadrantids, whose peak lasts a few hours, that decides the night.
- ZHR assumes an experienced observer who watches the sky for the whole hour
  with dark-adapted eyes. Most people count fewer.
- The Leonids' slope away from the peak is a guess, and the Lyrids' comes from
  the width the IMO gives, not from Jenniskens's table.
- The limiting-magnitude formula is used beyond its range under a city sky or a
  bright moon, and the raster knows nothing of a street light next to you. In a
  city the rates are probably too high.
- Not in the model: sporadic meteors (a few an hour, belonging to no shower),
  the radiant's drift over the weeks of a shower, haze and smoke, terrain and
  buildings, and outbursts.

No alerts are sent for meteor showers yet; see the [roadmap](roadmap.md).
