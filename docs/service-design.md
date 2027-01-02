# Service design: from one server to opennight.app

How OpenNight becomes a hosted service with a public dashboard, self-service
alerts and an admin page, while staying something another person can run on
their own Pi.

The dashboard, its public API, an admin page and a member page, where
an email subscriber signs in by a mailed code, changes their own alerts and
reports what they saw, exist, and the site is public at opennight.app. Public
sign-up and most admin actions do not yet: those sections are proposals.
What is left to build is in the [roadmap](roadmap.md#web-service-opennightapp);
choices that are the owner's are in
[Decisions for the owner](#decisions-for-the-owner).

## Summary of recommendations

| Question | Recommendation |
|---|---|
| How is the Pi exposed? | **Cloudflare Tunnel**, with only the public paths routed. |
| Admin authentication | **HTTP Basic auth with one password** (`ADMIN_PASSWORD`), or **the owner's own member sign-in** (`ADMIN_EMAIL`); off unless one is set. With the member sign-in `/admin` can be published; with the password alone, leave it off the public tunnel and reach it over Tailscale. |
| Member sign-in | **A short code mailed to the subscriber** and typed into `/account`, no passwords. Built: see [Member sign-in](#member-sign-in). |
| Public sign-up | **Email only, double opt-in**, with an unsubscribe link in every alert. SMS and inReach stay admin-created. |
| Abuse limits | Server-wide budgets in the app for anything that costs an upstream call or sends a message, and a part of each day's budget for one visitor. Edge rate limits against floods. |
| Data model | A `Recipient` table holds the address and its token (built); verification and caps join it with public sign-up. Add delivery status to `AlertLog`; keep SQLite, in WAL mode. |
| First step before going public | **Generate an `ADMIN_PASSWORD`**, do not make one up. The private JSON API takes it, and is off without one (`/subscribe`, `/subscriptions/…`, `/pairings`, `/check`, `/report`, `/docs`). |

## What exists now

- **Public dashboard** at `/` ([what it shows](dashboard.md)): static files, no
  build step.
- **Public JSON** under `/api/public/` ([the endpoints](http-api.md)).
  Pydantic-typed. The module has no database access at all, which is what
  guarantees no subscriber data can appear in it.
- **Admin page** at `/admin` ([Admin](admin.md)): read-only
  but for adding a person,
  404 unless `ADMIN_PASSWORD` or `ADMIN_EMAIL` gives it a way in.
- **Member page** at `/account`, with its JSON under `/api/member/`
  ([what a subscriber sees](alerts.md#changing-your-alerts),
  [the endpoints](http-api.md#member-endpoints)): a subscriber's own places,
  which they add and remove, and their reports of what they saw, 404 unless `PUBLIC_BASE_URL` is set.

## Public pages and admin pages

The split is by **who the data belongs to**:

| Surface | Audience | Contents | Auth |
|---|---|---|---|
| `/`, `/sky`, `/gallery`, `/meteors`, `/comets`, `/static/*`, `/api/public/*` | anyone | Space weather and model output, and whether the member page is at this address. Never a recipient, token, address of a subscription or log row. | none |
| `/account`, `/account/observations`, `/api/member/*` | a subscriber | Only that person's own subscriptions and observations. The page itself holds no data. | the token their browser got for a code mailed to their address, sent as a header |
| `/account#stop=<token>`, `/api/member/unsubscribe/<token>` | a subscriber | Stopping the alerts. | possession of the link in an alert email |
| `/account#alert=<key>`, `/api/member/push/shown`, `/api/member/push/answer` | a subscriber's phone | Saying that one alert's notification was shown, and whether they saw the aurora. Nothing is read. | possession of the one-time key that notification carried, for 24 hours |
| sign-up, `/confirm/<token>` (not built) | a subscriber | Confirming a sign-up. | possession of the link |
| `/sms/inbound` | Twilio | Inbound SMS webhook. | Twilio signature |
| `/admin`, `/api/admin/*` | the host | Everything about the instance, with subscribers' email addresses and phone numbers. inReach conversations are masked. | admin password, or the member sign-in of the address in `ADMIN_EMAIL` |
| the private API: `/subscribe`, `/unsubscribe/{recipient}`, `/subscriptions/{recipient}`, `/pairings`, `/check`, `/report`, `/health`, `/docs`, `/openapi.json` | the host | Includes recipients and inReach tokens. | admin password; off while none is set. `/health` is always open, and with a password set answers strangers only `{"status": "ok"}` |

Rules that keep the split honest:

1. The public modules (`src/opennight/public/`) never import the database,
   directly or through another module. An import rule and a test enforce it.
   Aggregates derived from subscribers (for example "42 people are subscribed")
   go through a deliberately written function with its own test, never a query
   in a public module.
2. A subscriber is identified by a random token in a link, never by their phone
   or email in a URL. The private `GET /subscriptions/{recipient}` lists a
   person's locations by phone number to whoever has the admin password; that
   shape must not become public.
3. Every admin route hangs off one router with the auth dependency, so a new
   route cannot forget it. The member routes that need a token hang off one
   router in the same way, and every query on it filters on the member the
   token belongs to. A test enforces both, and lists by name the routes that
   need no credentials.

## Admin authentication

**Recommendation: HTTP Basic auth against one password in `.env`
(`ADMIN_PASSWORD`, user name `admin`), disabled when the password is unset.** This
is what is built. The owner can also name their own member address in
`ADMIN_EMAIL`: their [member sign-in](#member-sign-in) then opens the admin
page, which sends the token in `X-Member-Token` (`Authorization` is where the
browser puts the password). The private JSON API takes the password only.

Why this and not something richer:

- A self-hosted instance has one admin. There are no accounts to manage, no
  user table, no session store, no password-reset flow.
- The browser handles the prompt and re-sends the credentials with the page's
  own requests, so the admin page needs no login form and no cookie.
- The secret lives where every other secret of this app lives (`.env`, mode
  600), and a self-hoster configures it the same way as Twilio or SMTP.
- It fails closed: no password and no `ADMIN_EMAIL`, no admin page (404, not a
  login prompt). With `ADMIN_EMAIL` and no password the page itself is served
  and its data is refused.

Its limits, and what covers them:

- **Basic auth sends the password with every request**, so it is only
  acceptable over HTTPS. Both Tailscale and Cloudflare Tunnel give HTTPS.
- **It is brute-forceable if exposed.** The app refuses passwords under 12
  characters; use a generated one. Better: do not route `/admin` or
  `/api/admin/*` through the public tunnel at all. Then the password is the
  second lock, not the only one.
- **No per-attempt lockout is built**, on purpose: a lockout on a shared
  password lets anyone lock the admin out. If the admin page is ever exposed
  publicly, rate-limit it at the edge instead.
- **Browsers send Basic credentials on cross-site requests.** That is harmless
  for the routes that only read. The routes that change or send something
  (`POST /api/admin/people`, and `POST /api/admin/inreach/<id>/subscribe` and
  `/test`) do not take the password at all: each needs the
  admin's member sign-in in `X-Member-Token`
  (`admin.require_admin_member`), a header no other site can make a browser
  send. A new admin route that changes state does the same. One that must
  work with the password needs a custom header (for example
  `X-Requested-With`) on every non-GET request and a check of `Origin`.

Alternatives considered:

| Option | Verdict |
|---|---|
| Tailscale only (no app auth; bind admin to the tailnet, or trust `tailscale serve` identity headers) | Good second layer, and the recommended way to *reach* the page. Not enough alone: a self-hoster without Tailscale would have an open admin page. |
| Cloudflare Access in front of `/admin` | Free for a few users and gives SSO and 2FA. Worth adding **if** the owner wants the admin page reachable from the public hostname. Depends on Cloudflare, so it cannot be the app's only mechanism. |
| Session login form (password → signed cookie) | Nicer logout and CSRF story, more code. Reasonable upgrade in phase 2 if Basic auth's prompt becomes annoying. |
| OAuth / passkeys | Too much machinery for one admin on a Pi. |

## Member sign-in

**Built: a subscriber signs in by typing a code that is mailed to the address
their alerts go to. There are no passwords.**

A subscriber's identity already is their address: the server has to reach it to
send an alert. A code sent there proves the same thing a login would, and a
login with a password would still need the address for a forgotten password.

How it works, and why:

- **The mail carries a code, not a key.** `/account` asks for the address,
  `POST /api/member/code` mails six letters and digits (`K7P-4XM`), and
  `POST /api/member/signin` trades the address and the code for the member's
  token. The code works for 15 minutes, for five tries and once. So a mail
  left in a mailbox opens nothing, a mail scanner that fetches every link
  finds none, and the code can be read on one device and typed on another.
  The letters and digits that are read as each other (0 and O, 1, I and L) are
  left out, which leaves about 9e8 codes: five tries a code, and the limits
  on how many are mailed, put guessing one out of reach.
- **The token stays in the browser.** The page's script keeps it in
  `localStorage` and sends `Authorization: Bearer <token>` to
  `/api/member/*`. It is never mailed and never in an address. There is no
  cookie, so a request from another site cannot act as the member, and the
  member routes need no CSRF check. The member API answers
  `Cache-Control: no-store`, and the page sends `Referrer-Policy: no-referrer`.
  One exception: the map of a member's observations loads Leaflet from unpkg
  and its tiles from OpenStreetMap, as the dashboard does. OpenStreetMap's
  tile policy asks for a referrer, so the tiles send the site's origin and no
  path. The tiles a browser asks for show OpenStreetMap roughly which region
  the member's places are in.
- **A member's photos are theirs until they share one.** A photo is two
  files in `PHOTO_DIR`, the picture and a small one, under a random name
  that is kept on the report's row. The name is never the row's id, because
  SQLite gives a deleted row's id to a later row. The server draws every
  upload again before it stores it (`photos.clean`): the files hold the
  pixels, turned upright, and nothing the camera wrote, whatever client sent
  them. A private photo is served only by
  `GET /api/member/observations/{id}/photo`, to the member whose report it
  is.
- **A shared photo is on a list, not copied.** Ticking "Show this photo
  to everyone" puts the photo in `public.json` in the same folder, with
  the time, what was seen, the Kp of that night and the place as the centre
  of a square of about 50 km (`photos.blur`). The public routes read that
  file and never the database, and they serve a picture only if its name is
  on the list, since private photos are in the same folder. The list has no
  address, no typed place name and no note. Each share is an agreement to
  the photo rules shown beside the box, and the first is recorded.
- **Photos show at once; the host looks after them afterwards.** There is no
  approval step. `opennight photos list` prints the public photos with the
  address that shared each, `remove NAME` takes one down (it stays its
  member's own), and `bar ADDRESS` closes the account of someone who broke
  the rules: its photos come down, its subscriptions are switched off, its
  browsers are signed out and `POST /api/member/code` mails it no
  code. While it is closed the check cycle skips it and no token signs it in,
  so a START reply or the address added again changes nothing. Nothing is
  deleted. `allow ADDRESS` lets it ask for a code again; its alerts stay off
  until it turns them on. `list` also prints the closed addresses. A new photo on a report is
  always private again. To stop showing a photo the list is written before
  the row is committed, so a failure leaves it shown and says so, never
  hidden on the member's page and still public. The list is written again at
  start and once a day, which also brings in a Kp that was looked up later. A
  correction on the member page and an answer that a later reply or report
  replaced are brought in at once, or then if the list cannot be written.
- **Nobody has to keep the email.** The browser stays signed in until "Sign
  out", or until it has not been used for 90 days: a phone in a drawer does
  not stay a way in, and someone who looks in now and then is never asked. Alerts and
  the answers to them need no sign-in. On a new device, or after signing out, the member asks for another
  code. Whoever can read the mailbox can get in; that is equally true of any
  password with "forgot my password". "Sign out everywhere else" on the page
  ends every sign-in, gives this browser a new one and ends a code that is
  waiting. Each browser has a token of its own, and the database has only the
  token's SHA-256 (`SignIn`), so a backup holds no browser's sign-in. There
  is no list of devices and no way to sign out one of them from another.
- **Opening a link never changes anything.** Mail scanners fetch the links in a
  message. `GET /account` returns a page with no data, and every change is a
  POST or PATCH with the token in a header. The one exception is the stop
  link's POST, which has its token in the path, as a mail program's own button
  sends it; this server's log leaves that token out, a proxy's may keep it, and
  it can only turn alerts off.
  The confirm and undo links of an
  email change and the stop link of an alert show a page with a button for the
  same reason, and so will the sign-up link when it is built.
- **Tokens and codes are stored as they are, not hashed**
  (`secrets.token_urlsafe(32)` for a token). A leaked database already holds
  the addresses, the places and the inReach reply tokens; a working sign-in
  adds little to that.
- **"Email me a code" cannot be used against strangers.** It mails only an
  address that is already an email recipient (one whose alerts were turned off
  still is, and can turn them back on), at most once a minute and twenty times a
  day per address (ten for one visitor), and 5 times a minute and 100 a day for the
  whole server (30 for one visitor).
  The mail goes out after the answer. A request
  that mails nothing leaves the code of the last mail as it is. Every refusal
  of a sign-in is the same sentence, whatever the reason. The limits are
  kept in memory and reset when the server restarts.
- **The page says when no alerts go to an address.** A member who types
  another address of theirs would otherwise wait for a mail that never comes.
  So `POST /api/member/code` does tell whether an address is a member here
  (it gets alerts, or the host invited it):
  a `404` for one that is not (a closed account included). It says so at
  most 5 times a minute and 50 times a day for the whole server, 10 for one visitor; past that an
  unknown address gets the answer a member gets. One thing still differs
  then: an address that gets a code is written to the database before the
  answer, so it answers a little later. Whether someone gets aurora alerts is
  little to learn.
  A `202` means the address is an email recipient, one whose alerts are all
  turned off included.
- **The upgrade signs everyone out once.** Before the code, the token itself
  was mailed, as a link that never expired. The step that adds the code's
  columns replaces every token, so those mails open nothing; each member
  signs in again with a code.
- **A new address has to agree before alerts go to it.** A signed-in member
  enters a new address and the server mails it a link,
  `/account#confirm=<token>`, good for 24 hours. The page that link opens shows
  a button, and only the button changes anything. So a mistyped address
  changes nothing unless whoever reads that mailbox presses the button, and
  nobody can point alerts at a mailbox that did not agree. Confirming changes
  the address everywhere it is stored in one
  transaction, ends every sign-in, so browsers signed in from the
  old mailbox are signed out, and mails a notice to the old address with the new one masked and
  an undo link. The request does not look at whether the new address already gets
  alerts here, so its answer cannot say; that change is refused when it is
  confirmed, where only the owner of that mailbox sees the answer. A second
  request replaces the first, and "Sign out everywhere else" cancels a change that is waiting.
  The confirm mail goes to an address someone typed, so it is limited like
  the sign-in code: once an hour per member and address, out of the same cap
  for the whole server. A link that no longer works (cancelled, replaced or
  used) does not count, so asking again mails a new one. Its hour is apart from the limit on the address's
  sign-in codes.
  A member also gets at most ten tries a day at a confirm mail, to any
  address and sent or not, so one sign-in cannot use up the cap and stop
  everyone's codes.
  Within that the hour is per address as typed, so `name+1@` and `name+2@`
  reach one mailbox; members are people the host added.
- **The old address can undo the change for 7 days.** Whoever is signed in
  can move the alerts to an address of their own, and so can a
  stranger who presses the button in a mail sent to a mistyped address. After
  that the old mailbox cannot sign in: its browsers are signed out and asking
  for a code mails nothing. So the notice it gets carries `/account#undo=<token>`,
  which, again by a button, moves the alerts back, ends every sign-in
  and tells the other address without a link. Nothing done from the new
  address can stop it: "Sign out everywhere else" leaves the undo alone, a second change is
  refused until the 7 days are over, and a request that passed its token
  check before the undo cannot write after it (every write to the row is
  conditional on the `manage_token` it read, which changes each time all sign-ins end). The cost is that the old mailbox keeps
  that power for a week, so a person who moves away from a mailbox someone
  else reads can have the change undone by them; then, and after the 7 days,
  the way back is the host, who changes the address in the database.
- **Off unless `PUBLIC_BASE_URL` is set**, and a code is only made and mailed
  when SMTP is configured (a collect-only server would write it to its log
  instead).
  A self-hoster who sets neither exposes nothing new.

What it does not cover yet: SMS and inReach recipients have a `Recipient` row
and a token but no way to be sent a code ([roadmap](roadmap.md#web-service-opennightapp)).
Two email recipients cannot be merged into one from the page. Not tested: that
every mail client keeps the `#` part of the confirm and undo links.

## Public sign-up and unsubscribe

**Recommendation: open sign-up for email only, with double opt-in.**

Flow:

1. A visitor picks a point on the map (or searches), a threshold, and enters an
   email address. `POST /api/public/subscriptions`.
2. The server stores a **pending** subscription and emails a confirmation link
   (`/confirm/<token>`, valid 24 hours). The response is the same whether or
   not the address is already known, so the form cannot be used to test who is
   subscribed (the sign-in page can, a few times a day).
3. The link opens a page with a button, and the button activates the
   subscription. Opening the link alone changes nothing, because mail scanners
   open links. Nothing is ever sent to an address that did not confirm, apart
   from that one confirmation email.
4. Every alert email already carries a stop link (`/account#stop=<token>`) and
   the `List-Unsubscribe` headers of RFC 8058, with
   `/api/member/unsubscribe/<token>`. They can only stop the alerts, and they have
   a token of their own (`Recipient.unsubscribe_token`), which a change of address ends. Nothing that signs a member in is in an alert: a code is mailed on request
   ([Member sign-in](#member-sign-in)).
5. Unsubscribing deletes the recipient's address; today it turns their places
   off (see
   [Data model](#what-must-change-in-the-data-model)).

Why email only:

- **Email is free.** A sign-up that turns out to be abuse costs nothing.
- **Each SMS costs money** and each inReach message costs the device owner
  money. An open form that can cause paid sends to a number someone typed is an
  invitation to abuse. SMS and inReach subscriptions stay admin-created
  (the admin page pairs an inReach; SMS has no form yet). If the owner wants public SMS later,
  the safe shape is: verify the number with a code, cap sends per day across
  the whole instance, and probably ask for the admin's approval per number.
- inReach pairing involves a capability token and a device the owner trusts;
  it should stay a conversation between the host and the device owner.

### Abuse limits

Three kinds of abuse, each with its own control:

| Abuse | Control |
|---|---|
| **Mail-bombing a third party** with confirmation emails | At most one confirmation email per address per 24 hours; a per-instance daily cap on confirmation emails (start at 50); pending rows expire after 24 hours and are deleted. |
| **Filling the database or the check cycle** | At most 5 active locations per recipient; a per-instance cap on active subscriptions (see scaling below); a cap on pending rows. |
| **Burning the upstream allowance** (Open-Meteo, Nominatim, the US Census address search, Photon) | Built: `/point`, `/tonight`, `/meteors`, `/comets`, `/nearby`, `/locate` and `/places` are cached and have server-wide per-minute and per-day budgets; grid requests are paced. A place name typed into a member's report has its own server-wide budget. |
| **Bots hammering the form** | Per-IP rate limit at the edge (Cloudflare: a free rate-limiting rule on `/api/public/subscriptions`); a honeypot field; add Cloudflare Turnstile only if bots actually show up. |

The app's budgets are **server-wide**: what they protect is this server's
allowance with its upstreams, and visitors are cheap to fake. Within a day's
budget one visitor gets only a part (`Budget.per_visitor`), so that a single
script does not use it up for everyone; several addresses together still can, and
an IPv6 line with more than one `/64` has several. Without `data/elevation.npy`
one visitor's searches in new areas can also reach the hourly stop on weather
calls (`_SEARCH_CEILING_HOUR`), which ends everyone's searches for up to an hour.
This is in the app because Cloudflare's free rate limit rule counts over 10
seconds and cannot hold a daily limit. A visitor is the address the request came
from, so the proxy has to be one the server trusts (`FORWARDED_ALLOW_IPS`); an
address on a private network is not counted, or everyone behind an untrusted
proxy would share one visitor's part.

### The scaling limit that matters

Open-Meteo's free API allows 600 calls a minute, 5,000 an hour and 10,000 a day
per IP, counting every coordinate. (The per-minute figure and the
per-coordinate counting are confirmed by the API's `X-RateLimit-*` response
headers; the hourly and daily figures are its published terms.) This, not the
Pi's CPU, is the first wall. What each part of the server uses, and how many
subscriptions fit beside it, is in
[Know the limits](self-hosting.md#6-know-the-limits). Keep the subscription cap
below that.

Open-Meteo's free tier is for non-commercial use. A free public aurora page
fits; charging for alerts would not, without their paid plan.

## Exposing the Pi

The app listens on one HTTP port. Something must give it a public HTTPS name
without opening the home network.

| | Tailscale Funnel | Cloudflare Tunnel | Small VPS reverse proxy |
|---|---|---|---|
| Custom domain (opennight.app) | **No.** Funnel serves only the `*.ts.net` name; a CNAME to it fails TLS. | Yes | Yes |
| Cost | Free | Free | ~$4–6 a month |
| Inbound ports on the home router | None | None | None (the Pi dials out to the VPS over WireGuard or Tailscale) |
| Hides the home IP | Yes | Yes | Yes |
| Path allowlist (publish `/` but not `/admin`) | No: a port is public or it is not | Yes, in the tunnel's ingress rules | Yes, in Caddy or nginx |
| Edge caching and rate limiting | No | Yes, free tier | Do it yourself |
| DDoS absorption | Limited, bandwidth-capped | Yes | The VPS takes it |
| Extra thing to run | Nothing (Tailscale is already on the Pi) | `cloudflared` on the Pi (arm64 package) | A server to patch, plus a tunnel |
| Dependency | Tailscale | Cloudflare terminates TLS and sees the traffic; the domain's DNS must be on Cloudflare | A VPS provider |

**Recommendation: Cloudflare Tunnel.**

- It is the only free option that serves the custom domain.
- It can publish exactly the public paths and leave everything else
  unreachable from the internet, which is the main safety property wanted
  here.
- The dashboard's JSON already sends `Cache-Control` headers. With a cache rule
  for `/api/public/*`, a popular night is served mostly from Cloudflare's edge
  and the Pi sees a trickle.
- The cost is a dependency on Cloudflare, which must run DNS for the whole zone
  (the free plan cannot take over one subdomain). opennight.app's is there.

The private JSON API stays off the tunnel and is reached over Tailscale. On
opennight.app the admin page goes through the tunnel, and the owner opens it with
the member sign-in. `/api/admin/` takes the password there too, with no limit on
tries, so the password must be a long generated one. A host who opens the page
with the password alone should leave `admin$` and `api/admin/` out of the path
rule below.

Tailscale Funnel remains fine for what the deploy guide already uses it for (a
webhook URL for Twilio) and for a self-hoster who is happy with a `ts.net`
address. The VPS route is the choice for a self-hoster who will not use
Cloudflare; the app does not care which is in front of it.

The tunnel's rules (`cloudflared` config):

```yaml
ingress:
  - hostname: opennight.app
    path: ^/($|sky$|gallery$|meteors$|comets$|account$|account/observations$|admin$|static/|api/(public|member|admin)/)
    service: http://localhost:8002
  - service: http_status:404
```

The app limits the sign-in codes itself. A member's address gets one a minute and
twenty a day, and all of them together 5 a minute and 100 a day; a request for an
address with no alerts uses up none. One visitor gets ten of an address's codes,
30 of the server's, and 20 tries at a code a day, so it takes several internet
addresses to use up a member's codes, or everyone's. The budgets for point checks,
best spots and the other searches have a part for one visitor too. Cloudflare's
free plan could not do this: its one rate limit rule counts over 10 seconds and
blocks for 10 seconds.
Add `sms/inbound$` to the path only when
Twilio should reach the server by this name.

The path rule is the second lock. The first must be in the app (next section),
because anything that can reach `localhost:8002` bypasses the tunnel's rules.

### Before the first public request

The app has the locks: `ADMIN_PASSWORD` for the private API, signature checks on
the Twilio webhook, a Content-Security-Policy on every page, and SQLite in WAL
mode. **Required before exposure**:

1. Do not set `TWILIO_VALIDATE_SIGNATURE=false`, and check that signatures are
   verified against the public `https://` URL, not the tunnel's internal one.
2. Run the tunnel on the same machine as the server. uvicorn takes the visitor's
   address from a proxy on 127.0.0.1 only, which is its default, so the log then
   shows real client addresses. In the container it needs `FORWARDED_ALLOW_IPS`
   ([Self-hosting](self-hosting.md)).
4. Open every page in a browser and look for anything the policy blocks.
5. Decide the map tile source (see decisions): OpenStreetMap's own tile servers
   are for light use.

## What must change in the data model

Today: `Recipient(id, channel, address, manage_token, created_at)`, one row per
address on a channel, plus `pending_address`, `pending_token` and
`pending_expires_at` while an email change waits for its confirmation, and
`undo_address`, `undo_token` and `undo_expires_at` while one can be undone, and
`unsubscribe_token` once an alert was mailed;
`SignIn(recipient_id, token_hash, used_at)`, one row per browser;
`Subscription(channel, recipient, recipient_id, address,
lat, lon, threshold, active, …)`, which still repeats the recipient string on
every row, because the check cycle and the replies read it; `AlertLog`;
`Observation`; `InReachConversation`. No migrations framework: each change is
an idempotent step in `db._migrate`.

Proposed, in the order needed:

1. **More on `Recipient`** (phase 3): `verified_at, source ("admin" |
   "public"), blocked, last_alerted_at`. This is where
   verification, the per-recipient location cap and the per-recipient send cap
   (today computed from `Subscription.last_alerted_at`) live. Admin-created
   recipients are inserted as verified. Keep the `recipient` string on
   `Subscription` until every reader has moved to `recipient_id`.
2. **Pending state**: `Subscription.status` (`pending | active | paused`)
   replacing the `active` boolean, plus `confirm_token` and
   `confirm_expires_at` on `Recipient`. Pending rows are deleted on expiry.
3. **Delivery outcome on `AlertLog`**: done. `delivery_status`
   (`sent | collected | failed`) and `delivery_error` are on the snapshot
   the alert was about, and the admin page lists them. A failed send is still
   `alerted=False`, so no reply links to it. The channel is the
   subscription's.
4. **Deletion**: unsubscribing a public recipient deletes the `Recipient` row
   and nulls `Observation.recipient` / `phone` on their reports, keeping the
   anonymous `(lat, lon, time, saw_aurora)` label for calibration. Today rows
   are only deactivated (which is right for SMS STOP/START, and should stay
   for admin-created SMS).
5. **Admin audit log** (phase 2): `id, at, action, detail`, written by every
   state-changing admin action. Not built: adding a person, pairing an inReach
   and sending it a test each write one line to the server log, with the
   address or the conversation masked.

Tokens are not hashed; [Member sign-in](#member-sign-in) has the reason.

Not needed: user accounts, a sessions table, or a move off SQLite. The grid and
all dashboard caches are in memory by design (one process); only cell
elevations are kept on disk.

Location precision is worth a decision: a public subscriber's coordinates are
personal data. Storing them rounded to 0.1° (about 10 km, the same rounding the
point check uses) loses almost nothing for cloud or aurora and means the
database never holds anyone's house.

## Build order

The phases, each shippable on its own, are in the
[roadmap](roadmap.md#web-service-opennightapp): go public read-only, then
admin actions, then public email sign-up. The last two can swap if public
sign-up matters more than admin comfort. Sign-up needs working SMTP with a
sending domain that has SPF and DKIM: confirmation emails from a personal Gmail
would land in spam and risk the account.

## Decisions for the owner

1. **Is the admin page reachable only over Tailscale**, or also on the public
   name? Decided for opennight.app: on the public name, with the member sign-in.
2. **Public sign-up: open to anyone, or invite-only?** Decided for the start:
   anyone can look, and only people the owner invites get alerts. Still open: is
   email-only acceptable for the public later, with SMS and inReach
   admin-created?
3. **Which mailbox sends public email?** Confirmation and alert emails to
   strangers want an address at the service's own domain with SPF and DKIM, not a personal
   Gmail.
4. **Caps to start with**: active subscriptions (at most what the
   [Open-Meteo allowance](self-hosting.md#6-know-the-limits) carries), locations
   per recipient (5), confirmation emails per day (50).
5. **Map area.** The default grid covers North America (27.5–70°N,
   167.5–52.5°W, 4,830 cells). Wider coverage takes proportionally longer to
   score (about 7 s on a Raspberry Pi 4 for the default); the cap is 6,000 cells.
6. **Map tiles.** The prototype uses OpenStreetMap's public tile servers,
   which are meant for light use. For a public site choose a provider with
   terms that fit (several have free tiers) or self-host tiles.
7. **Privacy**: store subscriber coordinates rounded to 0.1°? Delete the
   address on unsubscribe (recommended)? How long to keep `AlertLog` rows tied
   to a subscription?
8. **What may the public page show about the community**, if anything: a count
   of subscribers, recent "saw it" reports as anonymous dots? Nothing of the
   kind is shown today.
9. **Is "tonight" a product?** The dashboard shows NOAA's three-day Kp
   forecast and an hourly outlook at a point, but alerts are a nowcast. A
   forecast alert is an open item in the roadmap, and a public page will make
   people ask for it.
