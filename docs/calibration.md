# Calibration

The hand-set weights in the [visibility model](scoring-model.md) are a
reasonable guess. Calibration replaces the guess with weights fitted to what
people actually saw, so that a score of 40 means a 40 % chance.

## The data

- **Features.** Every check cycle logs the factor values the score used, and the
  score, for every subscription, whether or not an alert went out.
- **Labels.** Each alert asks "Saw it? Reply Y or N". A reply on any channel
  becomes an observation linked to the conditions of the alert it answers.
  A subscriber can also report a night, with or without an alert, on the
  [member page](alerts.md#changing-your-alerts). At one of their places it is
  linked to the conditions logged for the place nearest the time they looked,
  and refused if nothing was logged within 3 hours. At a site an alert sent
  them to it counts for that alert, like a reply. Anywhere else it is
  stored without conditions until the server's daily look-up in the
  archives reconstructs them. In each case it is refused if the sun was up.
  A subscriber has one label per logged snapshot: answer again to correct it,
  by a reply or a report, and the newest answer counts, or correct the report
  [on the member page](alerts.md#changing-your-alerts). A reply that only
  repeats the label changes nothing. Answers to an alert sent because
  [someone nearby saw the aurora](alerts.md#when-someone-nearby-sees-it) are kept but
  not learned from: such alerts pick out low scores on nights when there was something to see.
  Sightings (and blank nights) can also be logged with
  [`POST /report`](http-api.md#report-a-sighting) or imported from a
  spreadsheet with past conditions reconstructed from reanalysis (see
  [Collecting observations](collecting-observations.md)).
  A label on reconstructed conditions is weaker the older the night: the
  light pollution, the terrain and the geomagnetic pole are today's, and
  before the aerosol archive starts the haze is one fixed value.

Nights when you looked and saw nothing matter as much as sightings: the model
learns from the contrast.

## The fit

Because the score is linear in the log-factors, the fit is a logistic
regression on $x_i = \log f_i$:

$$
P(\text{saw}) = \sigma\Big(\beta_0 + \sum_i \beta_i x_i\Big)
$$

It is a maximum a posteriori fit with a Gaussian prior centred on the hand
weights. With no labels it returns the hand weights exactly; as labels
accumulate, it moves away from them only where the data support it. Each
fitted $\beta_i$ is directly comparable to its hand weight $w_i$.

Kp gets special treatment because it repeats what OVATION already says: its
prior is four times looser (so it is the one that gives way when OVATION
explains the sightings), its coefficient cannot go negative, and it can be left
out altogether with `--drop kp`.

## Running it

```bash
uv run opennight import --pending      # optional: conditions for reports that still wait for them
uv run opennight calibrate             # fit, print a report, write data/calibration.json
uv run opennight calibrate --drop kp   # the same without Kp
```

Once a day, at 12:00 by the server's clock (UTC in a container unless `TZ`
is set), the server reconstructs the conditions of
stored reports that have a place but no snapshot (member reports "somewhere
else", and `POST /report` with a `location`), the way a
[spreadsheet import](collecting-observations.md) does: up to 100 a day,
oldest first, one line each in the server log. `opennight import --pending` does
the same at once, for all of them, and prints the lines. The fit skips a
report until then. A night the weather archive or the Kp archive does not
answer for stays waiting for the next run, and a report made while the sun
was up is left out each time: `POST /report` takes any time, and the fit has
no feature for daylight.

With Docker: `docker compose run --rm opennight opennight calibrate`.

The command always prints the report, but writes the file only when there are at
least ten sightings and ten reports of nothing seen. With fewer it says so and
exits with status 1, and an existing file stays in use: delete it to go back to
the hand weights. A fit to one kind of
label alone would score every dark night near 100, or near 0.

The report gives the Brier score, ROC AUC, precision and recall at a threshold,
a reliability table, and k-fold cross-validated Brier score and AUC once there
are at least ten labels. Compare the cross-validated Brier score with and
without `--drop kp` to decide whether Kp earns its place. Expect heavy class
imbalance: visible nights are rare at mid-latitudes, and the prior does the
regularising.

Restart the server to load a new fit. It then reports itself as calibrated (on
the dashboard and at `/health`), and the score shown everywhere, the alerts'
"72% chance" included, is $100 \times P(\text{saw})$, still gated to zero in
daylight. Subscription thresholds then read directly as a percent chance. The
hand-weighted product stays available alongside it, and is what the server
falls back to when there is no `data/calibration.json`.
