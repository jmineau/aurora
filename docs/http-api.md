# HTTP API

Every server publishes its full, current schema: interactive docs at `/docs`
and the OpenAPI document at `/openapi.json`. This page is the overview.

There are two kinds of endpoint:

- **Private** endpoints manage subscriptions and observations. When
  `ADMIN_PASSWORD` is set they need HTTP Basic credentials (user `admin`);
  without it they are open to anyone who can reach the port. See
  [Admin page and access](admin.md).
- **Public** endpoints, under `/api/public/`, feed the dashboard. They are
  always open, cached, and never touch the database.

## Private endpoints

### Subscribe

```text
POST /subscribe
Content-Type: application/json

{
  "channel": "email",
  "recipient": "friend@example.com",
  "locations": ["Fairbanks, AK", "64.2,-21.9"],
  "threshold": 35,
  "max_drive_minutes": 120
}
```

| Field | Required | Meaning |
|---|---|---|
| `channel` | no | `sms` (default), `email` or `inreach` |
| `recipient` | yes, or `phone` | E.164 phone number, email address, or an inReach reply-link token or `inreachlink.com` link |
| `phone` | | Shorthand for an SMS recipient |
| `locations` | yes | Place names or `"lat,lon"` strings; one subscription each |
| `threshold` | no | Minimum score (0–100) to alert on; default 30 |
| `max_drive_minutes` | no | Up to 240; turns on [worth the drive](alerts.md#worth-the-drive) |

For inReach, aurora reads Garmin's reply page once to find the conversation and
stores the conversation as the recipient (see [Channels](channels.md#garmin-inreach)).

### Unsubscribe

```text
DELETE /unsubscribe/+12125551234
DELETE /unsubscribe/<email, inReach token or conversation id>
```

Deactivates every subscription of that recipient. Nothing is deleted.

### List subscriptions

```text
GET /subscriptions/+12125551234
```

### Pending inReach pairings

```text
GET /pairings
```

inReach conversations with the aurora mailbox that no active subscription uses
yet, each with its `conversation_key`, newest `token`, sender and last message.

### Check a point

```text
GET /check?lat=64.2&lon=-21.9
```

The current score and every factor for a coordinate.

### Report a sighting

```text
POST /report
Content-Type: application/json

{
  "saw_aurora": true,
  "location": "Logan, Utah",
  "observed_at": "2026-11-12T05:40:00Z",
  "intensity": 2,
  "note": "arc low in the north, 20 minutes"
}
```

Records an observation for [calibration](calibration.md) and links it to the
nearest logged conditions snapshot. Give `phone` or `recipient` to link it to a
subscriber's snapshots, and/or `location`. `observed_at` is UTC and defaults to
now; `intensity` is 0 (nothing), 1 (faint or camera only), 2 (visible glow) or
3 (bright).

### Health

```text
GET /health
```

The scheduler, calibration status, and which channels really send, e.g.
`"channels": {"sms": true, "inreach": false, "email": false}` (false =
collect-only), plus `mailbox_enabled` and `ntfy_enabled`. With
`ADMIN_PASSWORD` set, callers without credentials get only `{"status": "ok"}`.

### Twilio webhook

`POST /sms/inbound` receives SMS replies from Twilio: STOP/START/HELP keywords,
then Y/N answers to alerts. It needs no password, but a request that Twilio did
not sign gets a 403 (see `TWILIO_VALIDATE_SIGNATURE` in
[Configuration](configuration.md)).

## Public endpoints

| Endpoint | Returns |
|---|---|
| `GET /api/public/conditions` | Kp, OVATION summary, calibration status |
| `GET /api/public/grid` | The visibility grid: score, aurora in view, cloud, darkness, light pollution, moonlight, haze and elevation per cell |
| `GET /api/public/oval` | The OVATION oval, thinned to 2° cells |
| `GET /api/public/point?lat=&lon=` | A full check at one point (rounded to 0.1°) |
| `GET /api/public/tonight?lat=&lon=` | Hourly outlook for the coming night at a point |
| `GET /api/public/nearby?lat=&lon=` | Sites on a ~25 km grid within a 3 h drive, scored with local cloud |
| `GET /api/public/kp-outlook` | Observed and predicted 3-hourly Kp |
| `GET /api/public/locate?q=` | Coordinates of a place name |
| `GET /api/public/lightpollution.png?theme=` | The Bortle raster as a map overlay |
| `GET /api/public/elevation.png?theme=` | The elevation raster as a map overlay, if built |
| `GET /api/public/horizon.png?theme=` | Terrain height toward the pole (map box only), if built |

`/grid` answers 503 "being prepared" for about a minute after a restart.
`/point`, `/tonight`, `/nearby` and `/locate` can cost upstream calls, so they
share per-minute and per-day budgets across the whole server and answer 429
when one runs out, with the seconds to wait in `Retry-After`. Repeating a
`/nearby` search within 50 minutes is free.
