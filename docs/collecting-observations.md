# Collecting aurora observations (for calibration)

The model learns from **contrast** — nights the aurora was visible vs. nights it
wasn't. A log of only sightings can't calibrate anything; the single most useful
thing you can do is **record the blank nights too**. A "clear sky, looked north,
saw nothing" entry is as valuable as a photo.

An email subscriber can report a night on the
[member page](alerts.md#changing-your-alerts) instead: one of the last 7 days at
one of their places or at a site an alert sent them to, and one of any age at a
place they type in. The spreadsheet is for many nights at once and for people
who are not subscribers.

Fill in [`data/observations_template.csv`](https://github.com/opennight/opennight/blob/main/data/observations_template.csv) — one row per
time someone actually looked at the sky. Delete the three EXAMPLE rows first.

## Columns

| Column | Required | What to put |
|---|---|---|
| `observed_at_local` | yes | Local date + clock time you looked, `YYYY-MM-DD HH:MM` (24-hour). The importer derives the time zone from the location, so just use local wall-clock time. |
| `lat`, `lon` | preferred | Decimal degrees of where you were (e.g. `64.8378,-147.7164`). Leave blank if you don't know them and fill `place` instead. |
| `place` | if no lat/lon | A place name the importer can geocode, e.g. `"Fairbanks, AK"`, or a [plus code](dashboard.md#things-to-know). Quote it if it contains a comma. |
| `saw` | yes | `y` if the aurora was visible to the eye, `n` if not. |
| `intensity` | yes | `0` nothing · `1` faint / camera-only · `2` clear glow or arc · `3` bright / structured / moving. Use `0` whenever `saw=n`. |
| `notes` | optional | Anything useful: cloud, moon, direction you looked, how long, whether it was a photo. Quote if it contains a comma. |

## What counts as a good entry

- **Log every night you look**, sighting or not. Twenty "nothing" nights and five
  sightings is a real dataset; five sightings alone is not.
- **One row per session.** If you watched for an hour and it came and went, log the
  best moment (highest intensity) — or a couple rows if conditions changed a lot.
- **Camera-only counts as `saw=n, intensity=1`** if your eyes couldn't see it — the
  model predicts *human* visibility. Note "camera only" so we can revisit later.
- **Back-fill from photos:** each aurora photo you already have is a `saw=y` row —
  its timestamp and GPS (EXIF) give you `observed_at_local`, `lat`, `lon`. These are
  positives; they're most useful alongside the negative nights.

## What happens next

Run the importer:

```bash
uv run opennight import data/observations.csv
```

For each row it resolves the local time to UTC (from the coordinate's time zone),
reconstructs the sky conditions at that time and place from reanalysis (ERA5 cloud
+ PWV, CAMS aerosol, terrain, moon, light pollution), and stores a labelled
`Observation` the calibration fit trains on. Re-running is safe — already-imported
rows are skipped. A row whose cloud or Kp the archives cannot give (they run days
behind) prints an error and is not stored: run the import again later. A row made
while the sun was up is refused too, because the fit has no feature for daylight;
check its date and time. A row with a number that cannot be read (a `lat` of
`64.8378N`) prints an error as well, and the other rows are imported. You don't
need the alert server running to collect; a spreadsheet is enough.

The weather archive starts on 1 January 1940, and an earlier night cannot be
reconstructed. The aerosol archive starts later (August 2022 for its global data, by
Open-Meteo's documentation): before that every night gets the same low
background value. The light pollution and the geomagnetic pole are today's,
whatever the year.

Space weather (OVATION probability, Kp) is reconstructed from the archived Kp
index plus an auroral-oval model (`kp_oval.py`), so backfilled rows carry a
full factor vector. It's a proxy for the real OVATION grid — good enough to
condition storm-vs-quiet nights. The Kp stored is the higher of the block's
and of the 3-hour block before, as a [live check's](scoring-model.md#kp) is. Build the light-pollution raster first
(`uv run python data/download_bortle.py`) so Bortle isn't a constant.
