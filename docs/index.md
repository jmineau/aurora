# OpenNight

OpenNight is an open-source server for the night sky that you can host yourself.
It works out what you can really **see** from where you are: the aurora, meteor
showers, and the stars, planets and moon.

It started with the aurora. Most aurora tools stop at the geomagnetic forecast:
the Kp index, or NOAA's OVATION map of where the aurora is. Whether a person on
the ground sees it also depends on cloud, haze, the moon, light pollution, the
terrain toward the pole and how dark it is. OpenNight combines all of these
into one score, and learns from yes/no replies to its alerts so that the score
can become a calibrated chance of seeing it.

```text
OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

What it does:

- **Aurora alerts** by SMS (Twilio), email (SMTP) or to a Garmin inReach satellite
  messenger, one short line per alert, at most one per person every few hours.
  An email subscriber can also get them as notifications on their phone.
- **Worth the drive**: when home is cloudy but a site within your chosen drive
  is clear, the alert names that site instead.
- **A live aurora map**: the visibility score, the auroral oval and where it can
  be seen from, a full check at any point you click, the best spots within three hours, and an
  hour-by-hour outlook for tonight.
- **Meteor showers**: for any place, how many meteors to expect tonight and
  at each shower's peak, after the moon, light pollution, cloud and the
  radiant's height.
- **Sky chart**: the stars, constellations, planets and moon over any place and
  night, and how many of the stars its sky lets you see.
- **Comets**: while one is bright, when and where to look from any place, and
  whether it takes binoculars.
- **Ground truth**: every alert asks "Saw it?". Replies, and sightings you log
  yourself, are used to fit the model.

It runs on a Raspberry Pi or any machine with Docker, and costs nothing to run
with email alerts.

Where to start:

- **[Use it](use-it.md)**: the map, meteor showers, the sky chart, alerts and replies.
- **[Run your own](run-your-own.md)**: Docker or a Pi, configuration, channels.
- **[How it works](how-it-works.md)**: the visibility model and calibration.
- **[HTTP API](http-api.md)** and **[Development](development.md)**.

```{toctree}
:hidden:

use-it
run-your-own
how-it-works
http-api
development
```
