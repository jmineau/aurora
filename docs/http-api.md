# HTTP API

Every server publishes its full, current schema: interactive docs at `/docs`
and the OpenAPI document at `/openapi.json`, both private. This page is the overview.

There are three kinds of endpoint:

- **Private** endpoints manage subscriptions and observations. They need HTTP
  Basic credentials (user `admin`, password `ADMIN_PASSWORD`), and answer 403
  while no password is set. See [Admin page and access](admin.md).
- **Member** endpoints, under `/api/member/`, are what the
  [member page](alerts.md#changing-your-alerts) uses. They answer 404 unless
  `PUBLIC_BASE_URL` is set, and each subscriber reaches only their own
  subscriptions.
- **Public** endpoints, under `/api/public/`, feed the dashboard. They are
  always open, cached, and never touch the database.

A request body may be 64 kB at most (a photo 3 MB); a larger one gets a 413.
A 422 for a request that does not fit lists each fault with its `type`, where
it is (`loc`) and a sentence (`msg`). The value that was refused is not sent
back.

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
| `locations` | yes | Place names, `"lat,lon"` strings or [plus codes](dashboard.md#things-to-know); one subscription each. 422, and no subscription is stored, when one is not found or not on the globe |
| `threshold` | no | Minimum score (0–100) to alert on; default 30 |
| `max_drive_minutes` | no | Up to 240; turns on [worth the drive](alerts.md#worth-the-drive) |

For inReach, OpenNight reads Garmin's reply page once to find the conversation and
stores the conversation as the recipient (see [Channels](channels.md#garmin-inreach)).

An email address that a member moved their alerts away from answers `409`
while they can still [undo that](alerts.md#changing-your-alerts) (7 days).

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

Records an observation for [calibration](calibration.md). Give `phone` or
`recipient` to link it to that subscriber's nearest logged conditions snapshot,
and/or `location`. A report with a `location` is about that place, not the
subscriber's: it links to no logged snapshot and waits for the
[conditions there to be reconstructed](calibration.md#running-it).
With a recipient and no `location`, the recipient has one observation per
snapshot: a newer report replaces it. `observed_at` is UTC and defaults to now;
`intensity` is 0 (nothing), 1 (faint or camera only), 2 (visible glow) or 3
(bright).

### Health

```text
GET /health
```

The scheduler, calibration status, and which channels really send, e.g.
`"channels": {"sms": true, "inreach": false, "email": false, "push": false}` (false =
collect-only; for `push`, the server has no keys and sends no notifications), plus `mailbox_enabled` and `ntfy_enabled`. With
`ADMIN_PASSWORD` set, callers without credentials get only `{"status": "ok"}`.

### Twilio webhook

`POST /sms/inbound` receives SMS replies from Twilio: STOP/START/HELP keywords,
then Y/N answers to alerts. A number with no subscription gets no answer, and
nothing is stored. It needs no password, but a request that Twilio did
not sign gets a 403 (see `TWILIO_VALIDATE_SIGNATURE` in
[Configuration](configuration.md)).

## Member endpoints

With `PUBLIC_BASE_URL` unset they answer 404 (a body that is not valid JSON
gets a 422 first). Their answers, and a 401, send `Cache-Control: no-store`.

```text
POST /api/member/code
Content-Type: application/json

{"email": "friend@example.com"}
```

Mails a sign-in code (six letters and digits, shown as `K7P-4XM`) if the
address is an email member here (it gets alerts, or the host invited it), at most once a minute and
twenty times a day per address, ten of them for one visitor, and only when SMTP is configured. It needs no
token. The answer is `202` for a member's address, whether or not a
mail went out. An address the server does not know, or whose account the host has
closed (`opennight photos bar`), is mailed nothing and answers `404` with a
sentence that says so; after 5 of those in a minute or 50 in a day for the
whole server, or 10 in a day for one visitor, it answers the `202` instead.
A new code replaces the one before it.

```text
POST /api/member/signin
Content-Type: application/json

{"email": "friend@example.com", "code": "K7P-4XM"}
```

Trades the code for the member's sign-in token: `{"token": …}`. The code
works for 15 minutes, for five tries and once; capitals, spaces and the hyphen
do not matter. A wrong or old code, too many tries at it and an address that asked
for none are one `403` with the same sentence. One visitor can try 20 codes a day,
right or wrong; after that the answer is `429`, whatever the address.

```text
POST /api/member/email/confirm
Content-Type: application/json

{"token": "<the token from a /account#confirm=<token> link>"}
```

Finishes an [email change](service-design.md#member-sign-in). It needs no
sign-in token: the token mailed to the new address is the proof. It moves the
member's alerts to that address and returns `{"token": …}`, the member's new
sign-in token; every browser that was signed in is signed out, and the old address is
mailed a notice with an undo link (`/account#undo=<token>`). 404 for a token
that is wrong, used or older than 24 hours; 409, with nothing changed, when the
address already gets email alerts from this server.

`POST /api/member/email/undo` takes the token from the undo link in the same
body, for 7 days after the change. It moves the alerts back to the old address,
returns the member's new sign-in token and mails the other address a notice.
The same 404 and 409.

```text
POST /api/member/unsubscribe/<the token from an alert email>
```

Turns off all of that member's subscriptions, like `POST /api/member/pause`.
It needs no sign-in token and reads no body, so it takes the form a mail program
sends for its own "unsubscribe" button (`List-Unsubscribe=One-Click`, RFC 8058).
The answer is `204` whether or not the token belongs to anyone; `429` past 60
requests a minute for the whole server. `GET` on the same address changes
nothing: it redirects to `/account#stop=<token>`, the page with the button. The
token works until the member's address changes.

```text
POST /api/member/push/shown
Content-Type: application/json

{"key": "<the key a notification carried>"}
```

```text
POST /api/member/push/answer
Content-Type: application/json

{"key": "<the key a notification carried>", "saw_aurora": true}
```

What the service worker of the [notifications](channels.md#notifications-from-the-site)
sends, and the page a tap on one opens. Neither needs a sign-in token: the key
came in the notification of one alert. It goes in the body, never in the
address, which a server's or a proxy's log keeps. `shown` marks that alert's notification
as shown. `answer` stores whether the member saw the aurora, as a Y
or N reply to that alert does, while a reply would still count (24 hours);
the member's newer answer replaces the older. Both answer `204` whether or
not the key belongs to an alert, and `429` past a limit for the whole server
(120 a minute and 5000 a day for `shown`, 30 and 1000 for `answer`) or for one
visitor (500 and 100 a day).

The rest need the sign-in token as `Authorization: Bearer <token>`,
and answer 401 without a valid one. That token is never accepted in the path or
the query. An `{id}` in a path is a whole number from 1 to 2^63 − 1; anything
else answers 422.

| Endpoint | Does |
|---|---|
| `GET /api/member/me` | The member's channel, address, subscriptions (`id`, `address`, `nickname`, `lat`, `lon`, `threshold`, `max_drive_minutes`, `sighting_km`, `active`, `notify` and `email`, the channels of the place, and `score`: the last check's, or null when that was over an hour ago), `alerted_sites` (the sites their [worth the drive](alerts.md#worth-the-drive) alerts of the last 7 days sent them to, newest first, at most 5: `id`, `place`, `sent_at` in UTC, `timezone`), `photos`: whether the server keeps photos, `push_key`: the server's public key for notifications, or null when it sends none, and `has_device`: whether one of the member's devices gets them |
| `GET /api/member/observations` | The member's reports and replies that the fit can use, newest first, at most 1000, not paged. Each has `observed_at` in UTC, `timezone` of the place, `place`, `nickname` (the member's name for their place at that spot, or null), `saw_aurora`, `intensity`, `clouds`, `note`, `linked`, false while a report waits for its conditions, `elsewhere`, true for a report that is not on what was logged at one of their places (its time and place can be corrected), `lat` and `lon` of where they stood, and `sky`: the linked snapshot's `score`, `cloud_cover` (toward the aurora, not overhead), `kp_index`, `moon_illumination` (0 while the moon is down) and `reconstructed`, or null while not linked, its `id`, `photo`: whether it has a photo, or null when the server keeps none, and `public`: whether that photo is shared |
| `PUT /api/member/observations/{id}` | Corrects a report: replaces its `saw_aurora` (required), `intensity`, `clouds` and `note`, as in `POST /api/member/observations` below; one left out is emptied. A report whose `elsewhere` is true also takes `observed_at` and `location`, with `spot`, by the rules of a new report; one left out stays, and with another place or clock hour (UTC) the report waits for its conditions again. The photo stays. 204. 404 for a report that is not theirs, 409 when the member has another report for that place and hour, 422 for a value that makes no sense, a time a new report could not have, or a time or place for any other report, 429 and 502 as below. 401 when the member's address or sign-in changed while the place was looked up |
| `DELETE /api/member/observations/{id}` | Deletes a report and its photo. 204. 404 for a report that is not theirs. 503 when its photo cannot be deleted: the report then stays |
| `PUT /api/member/observations/{id}/photo` | The body is a JPEG of at most 3 MB: the member's photo of that night, replacing the one there (and private, even if that one was shared). The server draws it again, so nothing the camera wrote is kept. 204. 404 for a report that is not theirs or when `PHOTO_DIR` is unset, 413 when too large, 408 when the body takes more than a minute, 422 when not a JPEG or when the member already has 200 photos, 503 when the folder is missing or cannot be written |
| `GET /api/member/observations/{id}/photo` | That photo as `image/jpeg`; 404 without one |
| `DELETE /api/member/observations/{id}/photo` | Removes it. 204. 503 when the folder is away or a file cannot be written or deleted: the report then keeps its photo, shared if it was, and the member can try again |
| `PUT /api/member/observations/{id}/photo/public` | Body `{"agree": true}` (to the photo rules): shows the photo to everyone. 204. 422 without the agreement, 404 without a photo or for a report with no place, 503 when the folder is away or the list cannot be written |
| `DELETE /api/member/observations/{id}/photo/public` | Stops showing it. 204. 503 when the list cannot be written: the photo is then still shown |
| `PATCH /api/member/subscriptions/{id}` | Changes `threshold` (1–100, or 0–100 for the member `ADMIN_EMAIL` names; 422 below 1 for anyone else), `max_drive_minutes` (up to 240; `0` or `null` turns [worth the drive](alerts.md#worth-the-drive) off), `sighting_km` (50–500; `0` or `null` turns [alerts from sightings nearby](alerts.md#when-someone-nearby-sees-it) off) , `active`, `notify` (whether the place's alerts go to the member's devices) and `email` (whether they are mailed; they are anyway when no device took one), and `nickname` (up to 40 characters, named in the alerts instead of the address; empty or `null` takes it away). Only the fields sent change. 422 when `notify` and `email` would both be off. 404 for a subscription that is not the member's |
| `POST /api/member/subscriptions` | Body `{"place": …}` (a name, `"lat,lon"` or a [plus code](dashboard.md#things-to-know)), and optionally `spot`, `{"lat": …, "lon": …}`, where that name is, so that it is not looked up, `nickname`, and `active` (`false` for a place without alerts): adds a place with the default threshold and returns the member as `GET /api/member/me` does. 201. 422 for a place that is not found, 502 when the place search is down, 429 past the place-search limit, 409 for a place already on the page and for a sixth place. 401 when the member's address or sign-in changed while the place was looked up. A place that was removed comes back as the same subscription, with its settings, when the lookup gives the same coordinates |
| `DELETE /api/member/subscriptions/{id}` | Takes the place off the member's page and stops its alerts; returns the member. The row is kept, so its snapshots and the member's reports there stay. 404 for a subscription that is not the member's, or that is removed already |
| `POST /api/member/pause` | Turns all of the member's subscriptions off |
| `POST /api/member/observations` | Body `{"observed_at": …, "saw_aurora": …}` with the place as exactly one of `subscription_id` (one of the member's own), `alert_id` (the `id` of one of the member's worth-the-drive alerts of the last 7 days, as `alerted_sites` lists them) or `location` (a place name, `"lat,lon"` or a [plus code](dashboard.md#things-to-know) anywhere else), and optionally `spot` (`{"lat": …, "lon": …}`, where `location` is, so that it is not looked up), `intensity` (0 to 3, as for [`POST /report`](#report-a-sighting)), `clouds` (the sky they saw: `clear`, `partly` or `cloudy`) and `note` (up to 500 characters). With `subscription_id` it links what the member saw to the nearest snapshot logged for that subscription, within 3 hours, or stores it as with `location` when there is none or the night is more than 7 days ago. The member has one observation per snapshot: a newer report replaces it, and so does a Y/N reply to that snapshot's alert that disagrees with it. With `alert_id` it links to that alert's snapshot of the site, as a Y/N reply to the alert does, and replaces the member's earlier answer to it; `observed_at` must be in the 12 hours after the alert. With `location` it stores the observation with its coordinates and no snapshot, until the server's [daily look-up in the archives](calibration.md#running-it) reconstructs one; a newer report for the same coordinates in the same clock hour (UTC) replaces it. `observed_at` without a UTC offset is the local time at the place; it must be at or after 1940-01-01 UTC, where the weather archive starts. Answers `201` with no body and the stored report's path, `/api/member/observations/{id}`, in the `Location` header: its photo goes to that path plus `/photo`. 404 for a subscription or an alert that is not the member's; 422 for a time in the future, too old or outside the 12 hours after the alert, when the sun was up at the place, or for a `location` that is not found; 409 when the report it would replace has a photo (that one is corrected with `PUT` instead); 429 when the server-wide allowance of place searches is used up (coordinates and a full plus code are not searched for and still work); 502 when the place search does not answer; 401 when the member's address or sign-in changed while the place was looked up. Nothing is stored on a refusal |
| `GET /api/member/push` | The phones and browsers the member's notifications go to: `devices`, each with `id`, `label` (such as "Chrome on Android"), `created_at`, `last_sent_at` and `gone`, true once its push service said the address no longer exists |
| `POST /api/member/push` | Body: what the browser's `PushSubscription` gives as JSON, `{"endpoint": …, "keys": {"p256dh": …, "auth": …}}`, and optionally `subscription_id`, the place it was added from. Keeps it as one of the member's devices and returns the list with `this`, the device's `id`. When the member had no working device before, `notify` is then on for that place alone, or for every place without `subscription_id`, and `email` is on for all of them; otherwise it only turns `notify` on for that place. The page sends it only after a tap on "Turn on for this device". 404 for a `subscription_id` that is not the member's. The same `endpoint` again is the same device, which then belongs to the member who sent it last. 409 when the server sends no notifications (no `VAPID_` settings) and for an eleventh device, 422 for an `endpoint` that is not a plain `https://` address at the push service of Chrome, Safari, Firefox or Edge, and for keys that are not a P-256 point of 65 bytes and 16 bytes, as base64url |
| `POST /api/member/push/this` | Body `{"endpoint": …}`, the address the browser has from its push service. Returns the list as `GET` does, with `this`: the `id` of that browser's device, or null when it is not on the member's list. It adds and changes nothing, so a device that was removed stays removed |
| `DELETE /api/member/push/{id}` | Removes a device; returns the list. 404 for one that is not the member's |
| `POST /api/member/push/test` | Sends a test notification to the member's devices and says to how many it went. Not an alert: no snapshot, no cooldown, nothing to answer. 502 when no device took it, 409 when the server sends no notifications, 429 past 10 a minute or 200 a day for the whole server |
| `POST /api/member/email/test` | Mails a test to the member's own address and says so once the mail server took it. Not an alert: no snapshot, no cooldown, nothing to answer. 502 when the mail server did not take it, 409 when the server sends no email, 429 past 5 a day for a member, or 5 a minute or 50 a day for the whole server |
| `POST /api/member/token` | Replaces the token and returns the new one. Every other browser is signed out, a sign-in code that was waiting ends, and an email change that was waiting is cancelled; the undo of a confirmed one is not |
| `POST /api/member/email` | Body `{"email": …}`. Mails a confirm link to that address, at most once an hour per member and address while the link sent before still works, and answers `202` whether or not the address already gets alerts here. The member's address does not change until `POST /api/member/email/confirm`. 429 for an eleventh try within a day, to any address. 422 for something that is not a plain address or is the member's own; 409 for a member who is not an email recipient, and for 7 days after a change, while the old address can still undo it |

## Public endpoints

| Endpoint | Returns |
|---|---|
| `GET /api/public/conditions` | Kp, OVATION summary, calibration status |
| `GET /api/public/pages` | Which pages the header links to: `gallery`, whether the server keeps photos, and `member`, whether the member page is at this address. Needs no upstream data |
| `GET /api/public/grid` | The visibility grid: score, aurora in view, cloud, darkness, light pollution, moonlight, haze and elevation per cell. `fine` has the score, the aurora in view and the cloud again at 0.25° (28 km); it is null when the map's box is too large for it |
| `GET /api/public/oval.png` | The OVATION oval as a map overlay |
| `GET /api/public/point?lat=&lon=` | A full check at one point (rounded to 0.1°). `cameras` has up to three live sky cameras within 3,000 km where it is night, each with `name`, `url` and `km` |
| `GET /api/public/tonight?lat=&lon=` | Hourly outlook for the coming night at a point |
| `GET /api/public/meteors?lat=&lon=` | [Meteor showers](meteors.md) at a point (rounded to 0.1°): `hours`, the coming night with the expected meteors an hour from all active showers, the sun's, the moon's and the main shower's radiant altitude, cloud and limiting magnitude; `main`, the strongest shower of the best hour, and `main_share`, its part of that hour's meteors; `showers`, each with its dates, next peak, ZHR and the best hour around the peak (`peak_night`) and tonight (`tonight`), with the rate and the factors that lower it. `cloud_forecast` is false when no forecast could be had; a rate then assumes a clear sky. 429 past the server-wide limit |
| `GET /api/public/comets?lat=&lon=` | [Comets](comets.md) at a point (rounded to 0.1°): `comets`, the ones expected to be brighter than `bright_magnitude` (at most three), or else the single brightest with `bright` false. Each has its expected `magnitude`, distances, `nights` (five, with the `verdict` `eye`, `binoculars`, `telescope` or `down`, the best time, the comet's and the sun's height and direction then, what it `needed` to show by eye, the moon and the cloud), its `path` across the first night it is up, and `curve`, the expected magnitude from 30 days back to 60 ahead. `elements_at` is when the orbits were read from JPL. 503 until they have been read; 429 past the server-wide limit |
| `GET /api/public/nearby?lat=&lon=` | Sites on a ~25 km grid within a 3 h drive, scored with local cloud |
| `GET /api/public/sky?lat=&lon=&date=` | [The sky chart](sky-chart.md)'s night at a point (rounded to 0.1°): for each 15 minutes from noon to noon, the sidereal time, the sun's height, the height and direction of the moon and five planets, and the faintest star the sky shows with and without light pollution (with the sun up that number means nothing). `date` is the local date the night begins on, 1800 to 2050; today's if left out. Needs no upstream data |
| `GET /api/public/kp-outlook` | Observed and predicted 3-hourly Kp. `kind` is NOAA's word: `observed`, `predicted`, or `estimated` for the current UTC day, its hours to come too |
| `GET /api/public/kp-27-day` | NOAA's 27-day outlook: `issued`, and for each day from today (UTC) its `date` and the largest `kp` expected |
| `GET /api/public/solar-wind` | The solar wind of the last 6 hours: `steps`, 5-minute means of `bz` (north-south field, nT; negative is south), `speed` (km/s) and `density` (per cm³) as measured on the way to the Earth, and OVATION's hemispheric power (GW), `power` in the north and `power_south`, at the time of the wind it was worked out from. A value that is missing is null. 503 when the newest is over 30 minutes old |
| `GET /api/public/storm-watch` | NOAA's geomagnetic storm watch: `watch` with its highest `level` (G1 to G5 as 1 to 5), `start` and `end` over the storm days that are left (NOAA's days are UTC days), or null |
| `GET /api/public/locate?q=` | Coordinates of a place name, or of a [plus code](dashboard.md#things-to-know) |
| `GET /api/public/places?q=` | Up to five places whose name starts like `q` (3 characters or more), each with `label`, `lat` and `lon`: the suggestions under a search box. With `address=true`, US street addresses like `q` instead, which must begin with a house number. 429 past the server-wide limit, 502 when Photon or the US Census Bureau does not answer |
| `GET /api/public/photos?days=` | The photos members share, newest first, at most 500: `name`, `observed_at`, `lat` and `lon` (the centre of a square of about 50 km, not the place), `timezone` (of that centre), `saw_aurora`, `intensity`, `kp`. `days` is how far back (default 1; 0 for all). 404 when `PHOTO_DIR` is unset |
| `GET /api/public/photos/{name}.jpg` | A shared photo; `{name}_s.jpg` is a small one (480 px). 404 for a photo that is not shared |
| `GET /api/public/lightpollution.png` | The Bortle raster as a map overlay |
| `GET /api/public/elevation.png` | The elevation raster as a map overlay, if built |
| `GET /api/public/horizon.png` | Terrain height toward the pole (map box only), if built |

`/grid` can answer 503 "being prepared" right after a start; after a restart it
answers with the grid of the last run, as `updating`, if that is under an hour
old. `updating` is true
while a newer grid is being built: ask again in about 15 seconds. `stale` is true
when live data is missing and the grid may be out of date.
`/point`, `/tonight`, `/meteors`, `/comets`, `/nearby`, `/locate` and `/places` can cost upstream calls, so they
share per-minute and per-day budgets across the whole server and answer 429
when one runs out, with the seconds to wait in `Retry-After`. One visitor can take
a fifth of a day's budget, and a third of the `/nearby` searches: a visitor is an
internet address, or an IPv6 `/64`. An address on a private network has no limit of
its own. Repeating a
`/nearby` search of one of the last ten areas within 50 minutes takes no turn.
`/sky` costs processor time for a night it has not worked out yet, so those
are limited to 30 a minute for the whole server, and the last 100 are kept.
The nights under way or beginning within a day take no turn of those and are
always kept. A chart for a place and night that is not among the last 500 asked
for is limited as well, tonight's too, to 120 a minute for the whole server.
