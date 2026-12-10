# Aurora

Aurora is a small server that tells you when you are likely to **see** the
aurora from where you are, and shows it on a live map.

Most aurora tools stop at the geomagnetic forecast: the Kp index, or NOAA's
OVATION map of where the aurora is. Whether a person on the ground sees it also
depends on cloud, haze, the moon, light pollution, the terrain toward the pole
and how dark it is. Aurora combines all of these into one score, and learns
from yes/no replies to its alerts so that the score can become a calibrated
chance of seeing it.

```text
Aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

What it does:

- **Alerts** by SMS (Twilio), email (SMTP) or to a Garmin inReach satellite
  messenger, one short line per alert, at most one per person every few hours.
- **Worth the drive**: when home is cloudy but a site within your chosen drive
  is clear, the alert names that site instead.
- **A public dashboard**: a map of the visibility score with the auroral oval,
  a full check at any point you click, the best spots within three hours, and an
  hour-by-hour outlook for tonight.
- **Ground truth**: every alert asks "Saw it?". Replies, and sightings you log
  yourself, are used to fit the model.

It runs on a Raspberry Pi or any machine with Docker, and costs nothing to run
with email alerts.

Where to start:

- **[Use it](dashboard.md)**: the dashboard, alerts and replies.
- **[Run your own](self-hosting.md)**: Docker or a Pi, configuration, channels.
- **[How it works](scoring-model.md)**: the visibility model and calibration.

```{toctree}
:caption: Use it
:maxdepth: 2
:hidden:

dashboard
alerts
collecting-observations
```

```{toctree}
:caption: Run your own
:maxdepth: 2
:hidden:

self-hosting
deploy-raspberry-pi
configuration
channels
admin
```

```{toctree}
:caption: How it works
:maxdepth: 2
:hidden:

scoring-model
calibration
```

```{toctree}
:caption: Reference
:maxdepth: 2
:hidden:

http-api
```

```{toctree}
:caption: Development
:maxdepth: 2
:hidden:

development
service-design
roadmap
```
