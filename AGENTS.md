# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository. It holds
what the code cannot tell you: the rules, the reasons, and what is easy to get
wrong. What the server does and how to run it is in [`docs/`](docs/index.md),
published at https://docs.opennight.app/.

## Keep the docs current

Part of finishing a change, not optional:

- Changed what a user or self-hoster sees (a setting, an endpoint, alert text, a
  dashboard feature, the model)? Update the page in `docs/` that describes it.
- Finished something on the [roadmap](docs/roadmap.md)? Move it to Done as one line
  with its PR. Found a new limitation? Add it there. Read it before "fixing"
  something that may be a known trade-off.
- Changed a rule, a layer or a trap described here? Fix it here.

Describe how things are now. History belongs in git, and each fact in one place.

## What this is

A server for the night sky that anyone can host: an aurora map with alerts, meteor
showers and a sky chart. The aurora is its core: it alerts subscribers when the
chance of *seeing* it at their location is good, by SMS, email, Garmin inReach
or a notification from the site.
Other tools surface raw Kp or the OVATION probability; this one combines OVATION
with what decides whether a person on the ground can see it: clouds, aerosol,
moon, light pollution, terrain and elevation.

The long-term goal is to be *better calibrated than the alternatives* by fitting
the model to real observations. Prefer changes that make the model measurable,
calibratable and honest about uncertainty over changes that add hand-tuned
factors.

The service is called **OpenNight** in every text a person reads
(`messages.NAME`), and `opennight` only in the header of the pages and in the
picture for shared links (`static/social.png`; give a changed one a new file
name, since apps keep the old), where weight and colour split the two words.
The repository is `opennight/opennight`; the package, the command and the systemd
unit in the guide are `opennight`. What an install already has keeps its old name:
the database file (`aurora.db`), the member's sign-in in the browser
(`aurora-member-token`) and the compose variables (`AURORA_PORT` and the others).
Alerts keep the word "aurora" after the name, because the name alone does not say
what the alert is about.

## Physics the code must respect

The maintainer is an atmospheric scientist. When you touch the model, state the
physical reasoning and the assumption you are making; don't silently "fix" a
factor. The formulas are in [scoring-model.md](docs/scoring-model.md).

- **Aurora is emitted at ~100–400 km altitude**, so at mid-latitudes you see it
  low on the poleward horizon, not overhead. `f_ovation` takes the best visible
  OVATION value along the poleward and equatorward profiles
  (`geometry.best_visible_aurora`), never overhead alone. Terrain and the 60 km
  cloud sample are fetched poleward only, so the equatorward side uses a flat 0°
  horizon and overhead cloud when it wins.
- **OVATION "aurora probability" is P(aurora present)**, not P(a person sees it).
  The other factors are P(visible | present).
- **Kp and OVATION are correlated**: both come from the solar wind, so
  multiplying them counts the driver twice. `score.REDUNDANT_FACTORS` marks Kp;
  the hand model keeps it at exponent 0.5 and the fit can drop it.
- **Kp belongs to a 3-hour block of UTC**, and NOAA's one-minute estimate
  starts near zero with each block. The Kp used is never lower than the last
  finished block's (`factors/kp.py`), and `backfill.reconstruct_factors` logs
  the same. Change one, change the other. The archive's Kp is taken only from
  the block that contains the time: while the archive lacks that block, the
  backfill has no Kp, and never borrows a neighbour's.
- **Clouds are not equally opaque.** Low and mid decks block, cirrus dims. The
  cloud input is an effective opaque cover per layer, not total cover.
- **Water vapour does not absorb at the auroral lines.** `f_pwv` is a humidity
  proxy: keep its weight small.
- **A meteor shower's ZHR is not what a person sees.** `public/meteors.py`
  multiplies it by the sine of the radiant's altitude, by `r^(LM - 6.5)` and by
  the clear part of the sky (the effective opaque cloud cover again), with the
  limiting magnitude LM from the summed brightness of sky glow, moonlight and
  twilight ([meteors.md](docs/meteors.md)). The sky chart takes its LM from
  the same model: both call `public/limiting_magnitude.py`, and neither keeps
  a copy of it.
  Its observer reaches 6.5 under a natural sky, which ZHR needs. The shower
  table is the IMO's working list: change a value only from a source, and name
  it. A peak is a solar longitude, never a stored date.
- **A comet's magnitude is the whole coma's light, and a forecast.**
  `public/comets.py` asks a comet to be `COMA_MAGNITUDES` brighter than the
  faintest star the sky shows there: an assumption, marked as one
  ([comets.md](docs/comets.md)). JPL's M1 and K1 can be magnitudes off; don't
  tune them or the threshold by hand, bring in observed magnitudes.
- **It is a nowcast.** Alerts score conditions *now*, only where it is dark now.
  The one forecast is the dashboard's hourly outlook (`tonight.py`), which has no
  OVATION forecast and drives the Kp oval model with NOAA's Kp forecast. Alerts
  never use it.

## Layout

```
src/opennight/
  cli.py             the opennight command: serve, calibrate, import, photos, push-keys; each imports its own module
  main.py            FastAPI app: the routers, the background jobs, /health
  cycle.py           the check cycle: score every subscription, who is alerted, send, log
  checker.py         AuroraChecker: check() fetches the factors, assemble() scores fetched ones (no I/O)
  score.py           the score, the f_* conversions, the cloud layer model
  geometry.py        poleward and equatorward projection, sight-line extinction, best_visible_aurora()
  factors/           one module per input, each with fetch_*() -> *Result
  openmeteo.py       every Open-Meteo caller: rate limiter, HourlyCache, retries
  reach.py           "worth the drive": sites in the database, batched weather, site choice
  lattice.py         the ~25 km site lattice, distances, estimated drive times (pure)
  roads.py           OSRM table lookup: road nearest each reach site, drive time from home
  calibration/       the fit that turns a score into P(saw aurora)
    model.py         load a fitted calibration and apply it to a score; no DB
    fit.py           fit P(saw | conditions) from Observations; opennight calibrate
  photos.py          members' photos: clean, store, the public list with blurred places; opennight photos
  backfill.py        reconstruct past conditions for sightings in a CSV and for stored reports without a snapshot; opennight import
  kp_oval.py         Kp oval model, a stand-in for OVATION where there is none
  config.py          Settings, from the environment and .env
  db.py              SQLAlchemy models and the SQLite migrations
  observations.py    record Observations and link them to a snapshot; parse Y/N
  geocoding.py       Nominatim, with an on-disk cache; plus codes; Photon for suggestions while typing; US addresses from the Census Bureau to pick from
  messages.py        the alert texts (pure)
  channels/          how alerts go out and replies come in
    __init__.py      channel registry, deliver(), mask_recipient()
    base.py          the Notifier protocol
    sms.py           SMS notifier, Twilio wrapper, webhook signature check, STOP/START
    email.py         SMTP notifier
    inreach.py       Garmin inReach notifier
    push.py          notifications from the site (web push) to a member's devices; the key pair (opennight push-keys)
    inbox.py         IMAP poller: inReach pairing, email and inReach replies
  public/            what strangers may see; nothing in here imports the database or private/
    api.py           /api/public/*, the dashboard page and the gallery
    grid.py          dashboard map grid and oval summary, built in the background
    nearby.py        dashboard "best spots within 3 h": the reach lattice around a point
    tonight.py       dashboard hourly outlook at a point
    meteors.py       meteor showers at a point: the shower table, peak times, the expected rate (pure)
    comets.py        comets at a point: the orbit, the expected brightness, what the sky needs; the daily copy of JPL's list
    sky.py           the sky chart: moon and planet positions, /api/public/sky
    cameras.py       links to other people's live sky cameras near a point where it is night (pure)
    limiting_magnitude.py  the faintest star at the zenith, from sky glow, moonlight and twilight: for meteors.py, sky.py and comets.py (pure)
    common.py        what every page shares: security policy, static folder, Budget
    static/          every page: plain HTML, JS and CSS, no build step; nav.js is the header's links and what else every page shares;
                     sw.js is the service worker that shows notifications
  private/           the pages and the API that read or write subscribers' data: behind a sign-in, the admin password or a signed webhook
    json_api.py      the private JSON API, /docs, and the Twilio webhook
    admin.py         /admin: the overview, the calibration so far, inviting a person, and pairing and testing an inReach; the admin password or the admin's member sign-in
    member.py        /account, /account/observations and /api/member/*: a subscriber's own places and reports, by a mailed code
data/                scripts that build the rasters and the sky chart's star table, and the CSV template for opennight import.
                     The rasters (bortle.npy; optional elevation.npy, horizon.npy) are not in git
docs/                the documentation site
tests/               one file per module or feature; conftest.py has the shared fixtures
```

`Dockerfile` and `docker-compose.yml` are the self-hosting kit: one container
with its state in `./data`. The image installs the project editable so that the
package-relative `data/` paths resolve to the mounted folder.

## The scoring model

```
P(present)           = f_ovation^w · f_kp^w
P(visible | present) = f_dark · Π f_i^w_i   over cloud, aod, elev, moon, lp, pwv, horiz
score                = 100 · P(present) · P(visible | present)
```

`f_dark` is a hard gate (daylight scores 0). The log of the score is linear in the
log-factors, so the weights are the coefficients the calibration fits. **Preserve
this structure.** Easy to get wrong:

- **`FactorBundle.cloud_cover` is not total cloud cover.** It is
  `score.sightline_cloud_cover(...)`, the effective opaque cover on the line of
  sight. The alert text shows overhead *total* cloud, which people recognise.
- **`ovation_prob` already includes the terrain gate** and low-elevation
  extinction. `WEIGHT_HORIZ` defaults to 0 so the same ridge is not charged twice.
- **Live and backfill must build the same inputs.** `AuroraChecker.check` and
  `backfill.reconstruct_factors` call the same functions, and
  `TestLiveAndBackfillAgree` holds them together. Change one, change the other.
- **Pass the same emission height** in metres to `sample_distances` and
  `visible_aurora` / `best_visible_aurora`, so the profile reaches the right horizon.
- **`AlertLog` stores the bundle**, the exact inputs the score used, because the
  fit trains on those columns.
- **The map scores 78,000 places in one call** (`grid.score_fine`): `compute_score`,
  the `f_*` functions, the cloud functions and `apply_calibration` also take
  arrays. Use `np.maximum`, `np.clip` and the like there, not `max`, `if` or
  `math`, and return through `geometry.scalar`.
- **Don't fork the scoring.** The map, reach, nearby and tonight gather inputs
  their own way and then use the same path (`assemble`, or for the map
  `best_visible_aurora` → `FactorBundle` → `compute_score` → `apply_calibration`).

## Calibration

What it does and how to run it: [calibration.md](docs/calibration.md). Rules for
changing it:

- **With zero labels and nothing dropped, the fit returns the hand weights
  exactly.** Any new prior or bound must keep that (tested).
- Features come from the `f_*` functions in `score.py`, so they match scoring.
- With `data/calibration.json` loaded, `visibility_score` is `100·P(saw)`, still
  gated by darkness, and the weighted product stays in `heuristic_score`.
- A reply links to the newest `alerted` snapshot over all of that recipient's
  subscriptions in the 24 h before it was written (or up to 5 minutes after, for
  a slow clock), or to nothing if a later alert failed before that (a timed-out
  send may still have arrived). Only the newest attempt is known
  (`Subscription.last_alerted_at`), so a failed one that another has followed
  goes unnoticed. The per-recipient cap makes the snapshot unique per cycle, so
  `AlertLog.alerted` must be True only for the snapshot whose alert was sent (or
  would have been, when collect-only).
- **One label per recipient and snapshot.** `observations.record_observation`
  replaces the recipient's earlier label on the snapshot it links to, whether
  each came as a reply or as a report, or the fit would count that snapshot
  twice. A Y/N that agrees with the label leaves it as it is, and a report
  with its own `lat`/`lon` is always a new row. A new way for a subscriber to
  answer goes through it. A report from the member page (`new=True`) is
  refused instead when the label it would replace has a photo: the photo
  would stay on the new answer, and one sent with it would delete the first.
  Correcting a report (`member.correct_observation`)
  changes its row in place. Only one that is not on the log of a place
  (`ObservationOut.elsewhere`) can get another time or place, and another hour or place takes it off its snapshot, for
  `backfill.link_pending` to find a new one.
- A report from the member page at one of the member's places links to the
  home snapshot of that place nearest in time. With none within 3 h (its
  alerts were off), or for a night more than 7 days ago, it waits for its
  conditions like a report at a typed place: old rows of the log hold other
  inputs, and the fit must not get them (`member._goes_on_the_log`).
  It is refused when the sun was up there (the fit has no feature for daylight).
- A report from the member page at the site of one of the member's reach
  alerts (`alert_id`) goes on that alert's snapshot, like a Y/N reply to it:
  `record_observation(alert=...)`.
- A report at a typed place has no snapshot: `record_observation(link="later")`
  stores it with its coordinates, and `backfill.link_pending` (the server's
  daily `link_pending` job, and `opennight import --pending`) gives it a
  reconstructed one. It may be of any night since `weather.ARCHIVE_START`. `POST /report`
  with a `location` waits the same way but goes through `"nearest"`, which
  adds a new row each time: never send a member's report through that. A newer
  one at the same coordinates in the same clock hour (UTC) replaces it: the
  archives are hourly. `link_pending` leaves a report waiting rather than
  link it without Kp, and leaves out one made in daylight.
- Whether a label is a true or false positive or negative is derived at fit time
  from `alerted` and `saw_aurora`, never stored.

## Layers

A new channel or front end should touch delivery or presentation code only. If a
change for a channel or a page reaches into `score.py`, `AuroraChecker` or the
fetchers, reconsider the boundary. Import-linter contracts in `pyproject.toml`
enforce the first and third layer rules.

### Core

`score.py`, `geometry.py`, `factors/`, `AuroraChecker` and `calibration/model.py` never
import FastAPI, Twilio or the database, not even through another module; training
a calibration does, so it is apart in `calibration/fit.py`. Network I/O stays
inside `fetch_*`, conversions to [0, 1] in `score.py`. A new input is one module
under `factors/` in the same shape.

### Channels

`cycle._send_alert` is the only call site, through
`channels.deliver(channel, recipient, subject, body)`. A new channel is one class
in its own module implementing `base.Notifier`, added to `_REGISTRY` in
`channels/__init__.py`, plus a
way to accept its replies. No Twilio, Garmin or phone-number assumption anywhere
else.

- **`push` is the one channel no subscription names.** A member stays an
  email `Recipient`, and the phones and browsers they turned notifications on
  for are `PushDevice` rows. For a place of such a member with
  `Subscription.notify` ("App") on, and only on a server with the keys
  (`cycle._notifies`), `cycle._send_alert` delivers `email` and then
  `push`, and the alert is sent if either went. With `Subscription.email` off
  it delivers `push` alone, then `email` only when no device took it. So
  `email` off means nothing while there is no live device: the page shows it
  that way too (`uses` in `account.js`), and the first device turns it back on
  (`member.add_device`). `delivery_status` is the
  better of the two and `delivery_error` names the one that failed. Cooldown,
  cap and `alerted` are as for any alert. `AlertLog.push_key` is the one-time
  key the notification carried, set when a push service took it, and
  `push_shown_at` when the phone said it showed it. `/subscribe` refuses the
  channel.
- **The notification goes last, and nothing slow may follow it.** Its key is
  stored with the snapshot, which the cycle writes after the send; a phone
  that reports "shown" or answers before that finds no alert, and is not
  asked again. With the mail gone the alert went, so a notification that
  failed then is logged and not posted to `NTFY_URL` (`deliver(notice=False)`).
- **A device's address is a URL this server POSTs to**, so only the push
  services of the browsers are kept (`push.is_push_service`): anything else
  could name a machine on the host's own network. The check takes one plain
  form and refuses the rest (user name, port, backslash, space), because the
  HTTP client reads an odd address differently from a parser. It runs at
  registration and again at every send, and the send follows no redirect
  (`push._session`). Never log or return an address or its keys.
- **Only a tap on "Turn on for this device" adds a device** (`POST
  /api/member/push`). A visit asks which device the browser is (`POST
  /api/member/push/this`), which writes nothing, so a device removed from
  another browser stays removed. "Sign out" removes the browser's own, and
  the undo of an email change removes all of the member's
  (`member.undo_email`): a new way to end a sign-in must end its devices too.
- **Never send to a push service from tests.** The library has its own HTTP
  client, which `conftest.py` replaces with one that fails; a test gives
  `PushNotifier` its own `post`.

- A channel without credentials is **collect-only**: it logs what it would have
  sent, and snapshots are still logged.
- Every channel gets the same text from `messages.py`: at most 160 characters,
  the characters common to ASCII and GSM-7, always ending with the Y/N prompt.
  The one exception is a notification (`messages.format_notification`): the
  same line without its first words, which the phone shows as the title, and
  ending "Saw it? Answer yes or no.", because nobody can reply to one. Its
  answers are the two buttons of `static/sw.js` and the three of the page a
  tap opens; "Didn't look" stores nothing, so it never becomes a label.
  With the member page on, an email adds a line under it with the link that stops the emails,
  and the `List-Unsubscribe` headers. It makes both from the `stop_url` that
  `cycle._stop_url` passes through `deliver`; other channels ignore it.
- The messages that are not alerts are the member page's mails (`member._mail`):
  the sign-in code, the confirm link of an email change and the notices after
  it. They call the email notifier itself, only when SMTP is
  configured: a collect-only send would write the code or the link to the log.
  The admin's invite (`admin.add_person`) goes the same way, and carries
  nothing that signs anyone in. So does the admin's test message to an inReach
  (`admin.send_inreach_test`, `messages.TEST_MESSAGE`): it calls the inReach
  notifier itself, only when inReach is configured, has no Y/N prompt, and
  starts no cooldown and logs no snapshot. It has its own `Budget`, because
  each one costs the device's owner a message. A member's own test of their
  devices (`member.send_test`, `PushNotifier.push`) is the same kind: no
  key in it, so the phone shows no buttons and reports nothing.
- `deliver()` never raises. It logs an error and posts a notice to `NTFY_URL`,
  and the log line, the notice and the `Delivery` it returns all have the
  recipient masked. What became of the send goes on the snapshot the alert was
  about (`AlertLog.delivery_status`, from `Delivery.status`; a failed one has
  only the home snapshot), and `alerted` stays what links a reply, so a failed
  send is never `alerted`. The cooldown starts on every attempt, failed or
  not, so a broken channel is not retried every cycle. It is committed before
  the send: with no saved cooldown nothing is sent, and an alert whose snapshot
  cannot be saved afterwards is not sent again.
- Three checks in a row that score no place at all post one notice to
  `NTFY_URL`, and one more when a check scores again (`cycle._watch_scoring`).
  The count is in memory, and the notice names no subscriber: a topic may be public.
- **In the cycle's error handlers `db.rollback()` comes before anything reads a
  row**, the log line too: after a failed write a row's attributes raise until
  the rollback, and that error would end the cycle for everyone after it.
- Who is alerted is decided once per cycle in `cycle._select_alerts`, after every
  subscription is scored: threshold and cooldown, then one alert per (channel,
  recipient) per `RECIPIENT_ALERT_GAP_HOURS`, the best location winning.
- **A sighting nearby** (`cycle._seen_nearby`, `Subscription.sighting_km`) stands in
  for the threshold and nothing else: darkness, cooldown and the per-recipient
  cap hold. Its place is blurred (`photos.blur`) before any distance is taken from
  it, or a member with several places could work out where another lives. A
  recipient with a sighting of their own in the last hour is not told of
  another's. The alert's snapshot has `AlertLog.seen_km`, and the fit leaves it
  out: those labels exist because there was something to see.
- Email replies need an exact sender check: IMAP `FROM` is a substring match.
  And `From` is only what the sender wrote: `inbox.sender_confirmed` asks for
  the mail provider's `dmarc=pass`, from the topmost server's
  `Authentication-Results` only, since those below came with the mail. Parts of
  the provider's own are the sender's choice too, so every DMARC result in them
  must be a pass for that domain. Don't parse quotes and comments to find "the
  real one": that is what a forged mail plays with.
  Python's mail parser is slow or fails on some headers and may see another
  sender than the provider did, so `inbox._is_readable` looks at the raw bytes
  first, and nothing may parse a mail before it.
  The poller reads the mail of an address with an active email subscription
  or one alerted in the last 24 h, so the answer to an alert still counts
  after its member paused or stopped the alerts. Only the start of a mail is
  read (`inbox._TEXT_BYTES`).

**inReach** replies go through Garmin's undocumented web form, and each delivered
message costs the owner money:

- **Never send to Garmin from development or tests.** Use
  `InReachNotifier(transport=httpx.MockTransport(...))`.
- The token and the message `Guid` change per message; `ConversationId` and the
  account ids don't. So a recipient is the conversation key of an
  `InReachConversation` row, which `inbox.py` refreshes from each email.
- Only HTTP 200 with `"Success": true` counts as sent.
- **At most one POST retry**, only when the message cannot have been delivered: a
  connection error or a non-2xx answer. Never after an HTTP 200 or a timeout,
  which may have been billed.

### Public pages and API

The design and what is not built yet: [service-design.md](docs/service-design.md).

- **Nothing in `public/` imports `opennight.db`, `private/` or `channels/`, directly
  or through another module.** That guarantees no recipient, token or log row can reach a public
  response. New public data is a new typed field, added on purpose.
- Public endpoints are cached. Those that can cause upstream calls per request
  take from a server-wide `Budget`, with `who=visitor(request)` so that one
  visitor gets only a part of the day. A private address is nobody
  (`common.visitor`): behind a proxy the server does not trust, all visitors have it.
- **A new route goes on `json_api.legacy`, `admin.router`, the public `api`
  router or one of the two member routers, never on `app`.** `legacy` (the
  private JSON API and `/docs`) takes the admin password, and is off while
  `ADMIN_PASSWORD` is not set. `member.router` needs a
  member's token; `member.unguarded` needs none, so a route there must hold no
  subscriber data and answer the same whoever asks. The exceptions are
  `POST /api/member/code`, which says when no alerts go to an address (a
  member who typed the wrong one must be told) but only a few times a day
  (`_no_alerts_budget`), `POST /api/member/signin`, which checks the mailed
  code itself,
  `POST /api/member/email/confirm` and `/undo`, which check the token mailed
  to the new or the old address themselves,
  `POST /api/member/unsubscribe/{token}`, whose token
  (`Recipient.unsubscribe_token`, in every alert email) can only turn that
  recipient's alerts off; it answers the same for a token nobody has, and
  `POST /api/member/push/shown` and `/answer`, whose key
  (`AlertLog.push_key`, in one alert's notification) can only mark that alert
  as shown and answer it as a Y/N reply does, for as long as a reply counts;
  both answer the same for a key nobody has and take from a `Budget`. The
  key is in the body, never in the path: an access log keeps paths. The
  service worker sends them, and it cannot read the sign-in. A test lists the only unguarded
  routes by name: a new one on `member.unguarded` is added there on purpose.
  `json_api.unguarded` is for the Twilio webhook alone, which checks its signature.
- **The member routes** (`member.py`) are 404 unless `PUBLIC_BASE_URL` is set.
  A member is a `Recipient`, found (`db.signed_in`) by the bearer token their
  browser got for a mailed code (`POST /api/member/signin`). Each browser has its
  own, a `SignIn` row with only the token's hash, which ends after 90 days
  without use (`db.SIGN_IN_TTL`). The token is never mailed: a
  mail may carry a code that lasts minutes, or a link that does one thing
  once. Every query on `member.router` filters on that
  `Recipient.id`; an id that belongs to someone else answers like one that does
  not exist. Observations have no `recipient_id`: a member's own are the rows
  under their address (`Observation.recipient`). The sign-in token goes in a header, never in a path, a query or a cookie,
  and a GET never changes anything but `SignIn.used_at`: mail scanners open links.
- **Whatever ends all of a member's sign-ins does two things**: a new
  `Recipient.manage_token` and `db.end_sign_ins`. `manage_token` signs nobody in
  and is never handed out; it is how a write that was decided before can tell.
- **Only the host sets a threshold below `member.MIN_THRESHOLD`**: at 0 a
  place alerts as often as the cooldown allows, by day too. The check is in
  `member.update_subscription`; a new route that takes a threshold from
  anyone but the host needs it too.
- **A member's photo** is two files in `PHOTO_DIR` (the picture and a small
  one) named by `Observation.photo`, a random name and never the row's id.
  Every upload goes through `photos.clean`, which draws it again without the
  camera's metadata. The server never creates the folder (a drive that is not
  mounted must refuse the upload). A photo is its member's alone until they
  share it (`Observation.photo_public_at`); then it is in `public.json`, which
  `photos.write_public` rewrites from the rows after every change to a photo
  or to what its report says, at start and once a day. To stop showing a photo, write the list before
  the commit (`photos.unlist`): the public routes go by the list. The public
  routes read that file, never the database, serve only names on it, and get
  the place only as `photos.blur` gives it (about 50 km). Nothing else about a
  member may go into that file.
- **A closed account** (`Recipient.barred_at`, set by `opennight photos bar`) gets
  nothing: the check cycle skips its subscriptions, `require_member` refuses
  its token, `request_code` mails it no code, the mailbox poller reads no
  reply from its address and a notification's key answers nothing. A new way
  to get alerts or a token must check it too.
- **A place a member removed stays as a row** (`Subscription.removed_at`,
  with `active` off), so its snapshots and reports keep their place and its
  id is never given to another place. Whatever lists a person's places or
  switches subscriptions on must leave those rows out, as `_own_subscription`,
  the admin overview and the SMS `START` reply do.
- **A member's address is stored three times**: `Recipient.address` and the
  `recipient` string on their `Subscription` and `Observation` rows, which the
  check cycle and the replies read. `member._move` changes all three in one
  transaction and clears `unsubscribe_token`, or a link mailed to the old
  address could stop the alerts of the new one; anything else that renames a
  recipient must do both.
- **Nothing the signed-in member does may stop the undo of an email change**
  (`Recipient.undo_*`): it is the old mailbox's way back from a change someone
  else made. "Sign out everywhere else" leaves it, and a second change waits until it expires.
  Nor may the host by accident: a route that makes a recipient for an email
  address calls `admin.refuse_undoable` first.
- **Write a `Recipient` row through `member._write`**, which changes it only if
  `manage_token` is still the one the request read. FastAPI runs the token
  check and the handler as separate steps, and a confirm, an undo or "Sign out
  everywhere else" can finish in between; each replaces `manage_token`, so a write decided
  before one of them must not land after it.
  A route that searches for a place before it stores something under the
  member's address (`add_place`, `report_observation`, `_move_report`) calls it
  after the search, with `manage_token` as the only value: a search takes seconds.
  The two writes of `sign_in` are the exception: it has no member yet,
  so each carries its own condition in the statement (the tries left, then
  the code and the `manage_token` it read). So is `cycle._stop_url`, which only fills an
  empty `unsubscribe_token`.
- The modules in `private/` import the database, so the public modules must not
  import them (the import-linter contract names the folder).
- The admin page shows subscribers' email addresses and phone numbers in full. It
  masks inReach conversations and never returns an inReach token.
  **An admin route that changes state takes `admin.require_admin_member`**
  (the admin's member sign-in only), as `POST /api/admin/people` does:
  browsers send Basic credentials on cross-site requests, so the password
  must not be enough. One that has to work with the password needs the CSRF
  check from the design page first.
- `admin.require_admin` passes with the password or with the sign-in token of
  the member `ADMIN_EMAIL` names (`X-Member-Token`). The page alone is on
  `admin.page`, which is open when `ADMIN_EMAIL` is a way in: the page must
  stay free of data, and a route that returns data goes on `admin.router`. The
  legacy JSON API takes the password only (`require_admin_password`).
- **A request body is at most 64 kB** (`main.BodyLimit`), because FastAPI reads
  and parses a body on the event loop before the route is asked. GET is left
  out: no GET route may take a body. A route that
  takes more reads the body itself with its own limit, as the photo upload
  does, and is excepted there by its whole path (`main._PHOTO_PATH`). The 422 answer (`main.invalid_request`)
  never sends the refused input back.
- **An answer that many visitors ask for is made once and kept**, not once per
  request: the map's body with its grid, a sky chart per place and night. A
  public route that takes more than a few milliseconds of processor per
  request needs a cache, a `Budget` or both.
- **A long calculation must let other requests in between** (`test_event_loop.py`
  measures it). `asyncio.to_thread` is enough unless the code keeps making a call that
  gives up Python's lock for a moment (`np.interp`, or `Path.exists()`, as the raster
  loaders do while their file is missing). Such a call every few milliseconds keeps
  the event loop from ever getting the lock. Put an `await asyncio.sleep(0)` in the
  loop instead, as `nearby.sites_near` does. Run one such calculation at a time
  (`api._report_lock`, for meteors and comets): each more thread makes the others wait
  longer.
- Every page runs under `public.common.CONTENT_SECURITY_POLICY`: no inline script,
  style or event handler, and a new external host must be added to the policy.
- **The service worker is `/static/sw.js`**, served with
  `Service-Worker-Allowed: /` so that it covers the pages at `/` without a
  route, or a tunnel path, of its own. It must never handle `fetch`: it only
  shows pushes and takes their answers, so a page loads as it does without it.
- Build the DOM with `textContent`, never `innerHTML`: inReach messages and place
  names are untrusted.
- **The sky chart has one formula in two places**: `sky.altaz` and
  `sky.of_date` in Python, for the moon and planets, and the same in
  `static/sky_math.js`, for the stars. A test runs both where `node` is
  installed. Each number in `sky.py` and each row of `sky_stars.json` was read
  from the source named beside it: change one only from a source, and name it.

## Upstream data

- **Road data (`roads.py`) is asked for once per home point per process** and
  kept in memory: two requests for a 3 h radius, a second apart. The default
  `OSRM_URL` is a public demo server (one request a second, no uptime promise),
  so nothing may call it per cycle or per public request. Without an answer
  reach falls back to the straight-line estimate; a failed lookup waits an hour.
- **Every live Open-Meteo request goes through `openmeteo.get(client, url, params,
  cost)`**, cost being the number of coordinates. The free tier counts each
  coordinate as a call (600 a minute, 10,000 a day per IP), so all callers share
  one limiter. It also counts the last 24 hours: the public searches stop at
  `public/api.py`'s `_SEARCH_CEILING` and `_SEARCH_CEILING_HOUR`, which keeps the rest for the alerts and the map.
  A request that could not connect is taken off that count, since Open-Meteo
  never saw it; one that was sent stays on it, whatever came back.
- **Cloud, water vapour and AOD come from a shared `HourlyCache`**: three days of
  hourly forecast per coordinate, reused for an hour. The cycle calls
  `checker.prefetch(locations)` first, so each `check` reads the cache; a
  subscription costs 72 coordinates a day. Reach and nearby use the same cache.
  The map takes its cloud, water vapour and ground height from one GFS file an
  hour instead (`factors/gfs.py`), because Open-Meteo counts every cell as a call;
  only its haze comes from Open-Meteo, at coarse points kept for six hours.
- A failed refresh falls back to the older forecast while it is under 6 h old and
  covers the hour; the map's haze while it is under a day old
  (`grid.AOD_STALE_LIMIT_S`: a cache's `stale_limit_s` must be more than its
  `ttl_s`, or no forecast ever stands in). The next try of a forecast is a
  minute later (`openmeteo.RETRY_AFTER_S`), not at the next check of the
  cycle, and once one request of a refresh has failed, the rest of what an
  older forecast covers is not asked for in that call. When a build of the
  map fails, it serves its previous grid as stale and tries again two minutes
  later (`grid._RETRY_AFTER_FAILURE_S`). A GFS file holds one
  hour, so the map marks a grid made with an older one as stale. After a start
  the grid the server wrote as it stopped (`grid.keep`, `data/grid_kept.json`)
  stands in until the first build, if it was under an hour old at the start
  and has this version's fields. A field added to or taken from `GridSnapshot`
  needs no migration; one that changes what it holds, or a new time field,
  needs a look at `grid.restore`. The NOAA
  caches fall back the same way (OVATION 1 h, Kp and the solar wind 30 min, the Kp outlook 6 h).
  The last copy of the storm watch stands in until its days are over.
  For OVATION, Kp and the solar wind the limit counts from the time inside the data too: a
  file NOAA stopped updating is a failed refresh, however well it downloads.
  OVATION's time is the one its grid is for, about an hour after its
  observation, so a frozen grid is used until about 2 h after that observation.
  Each NOAA feed is downloaded by one caller at a time (a lock per feed); the
  others wait and read its copy, so a download has a limit for the whole of
  it (`_DOWNLOAD_SECONDS`). A failed one is not tried again for a minute, or
  for 5 s when there is no copy to fall back on.
- **JPL's comet list is one request a day**, by the server's job
  (`comets.refresh_job`): 4,100 orbits, of which the 30 brightest of the
  coming month are kept in memory. Nothing asks JPL per request or per cycle.
  A failed download keeps the old copy, which is used for 30 days; a restart
  has none and asks again.
- **Reach** pre-screens sites with a clear-sky score and fetches weather only for
  those that could still win, so a quiet night costs nothing. A new factor must
  be set to its clearest value in that screen, or good sites are dropped.
- **A name that is still being typed goes to Photon** (`geocoding.suggest`),
  never to Nominatim, whose usage policy forbids autocomplete.
- **The US Census address search guesses** (a street in Kentucky for one in
  London, Ontario), so its answers (`geocoding.us_addresses`) are only ever
  offered to a person to pick from. `geocode` never uses them.
- **Every Nominatim request goes through `geocoding._nominatim`**, which spaces
  them a second apart, as its usage policy asks.
- Per-site elevation and horizon are fetched once and stored on `Subscription`
  or `ReachSite`. The Bortle class is read from the raster every cycle and the
  stored copy updated, so rebuilding `data/bortle.npy` reaches existing rows after a restart (the
  raster is loaded once per process).
- **The rasters do not share a layout.** A cell of `bortle.npy` is a pixel of
  NASA's image and begins at a multiple of 0.1°, so its centre is half a cell
  on: `fetch_light_pollution` interpolates between the four centres around a
  place, and the overlay draws a row with `floor`. A cell of `elevation.npy` or
  `horizon.npy` is centred on a multiple (`round`).

## Conventions

- Python ≥ 3.11, `uv`, `src/` layout. The commands are in
  [development.md](docs/development.md); `uv run just quality-check` runs what CI
  runs.
- Ruff for lint and format (NumPy docstrings; a missing docstring is allowed),
  pyrefly with no baseline (fix new errors), pytest with warnings as errors.
  `zip()` takes an explicit `strict=`: `False` only where an upstream API decides
  a length.
- **Tests are offline.** `conftest.py` makes the real HTTP transport raise and
  empties the limiter and the forecast cache around every test. Use
  `httpx.MockTransport` or test the pure function.
- Settings are validated at import. Every setting is in `config.py`, commented in
  `.env.example` and described in [configuration.md](docs/configuration.md): keep
  the three together. Credentials for a channel are all-or-none.
- **Model types**: `Mapped[T | None]` is a nullable column. A plain `T` with
  `nullable=True` may be NULL in the database, but its default means the code
  always has a value.
- **Schema changes**: there is no Alembic, and `create_all` only creates missing
  tables. Add an idempotent step to `db._migrate` and test it from the raw old
  DDL (`tests/test_migration.py`). A new nullable column is an `ALTER TABLE`;
  SQLite can't drop a column or a NOT NULL in place, so rebuild the table as
  `_migrate_subscription_channel` does.
- **The log names no place and nobody.** A log call gives a row's id, never an
  address, coordinates, a token or what someone wrote. `main.PrivateFormatter`
  takes the rest out of every finished line (what follows a `?` in a URL, email
  addresses, phone numbers, conversation ids), because an upstream error's text
  holds the whole URL. uvicorn runs with `log_config=None` so that its lines go
  through it too, and httpx logs only warnings. Two exceptions: a collect-only
  channel writes an alert's text, and an answer of Garmin's that was not
  understood is logged with its first 500 characters.
- SQLite runs in WAL mode: a backup needs `aurora.db`, `-wal` and `-shm`
  together, or `sqlite3 .backup`.
- A write waits for SQLite's lock 30 s in a worker thread (a sync route) and 5 s
  on the event loop, where the wait stops the whole server
  (`db._set_lock_wait`). Keep a new route that writes sync.
- To try a change beside a running service, start
  [a second copy](docs/development.md#running-a-second-copy), and stop it by the
  PID you started: a `pkill` by name also matches the live service.

## Documentation site

Sphinx and MyST, one version, no Python API pages. The theme puts every entry of
the root toctree in the top bar, so `docs/index.md` lists only the five section
pages; a new page goes in a section's toctree. Warnings fail the build. Link to
files outside `docs/` by their GitHub URL, since Sphinx cannot resolve them. The
README is a short summary that links to the site.
