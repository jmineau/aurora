# Service design: from one server to aurora.mineau.net

How Aurora becomes a hosted service with a public dashboard, self-service
alerts and an admin page, while staying something another person can run on
their own Pi.

The dashboard, its public API and a read-only admin page exist. Public sign-up,
admin actions and the public address do not yet: those sections are proposals.
What is left to build is in the [roadmap](roadmap.md#web-service-auroramineaunet);
choices that are the owner's are in
[Decisions for the owner](#decisions-for-the-owner).

## Summary of recommendations

| Question | Recommendation |
|---|---|
| How is the Pi exposed? | **Cloudflare Tunnel**, with only the public paths routed. |
| Admin authentication | **HTTP Basic auth with one password** (`ADMIN_PASSWORD`), off unless set, and `/admin` **not** routed through the public tunnel: reach it over Tailscale. |
| Public sign-up | **Email only, double opt-in**, with a signed unsubscribe link in every alert. SMS and inReach stay admin-created. |
| Abuse limits | Edge rate limits per visitor, plus server-wide budgets in the app for anything that costs an upstream call or sends a message. |
| Data model | Add a `Recipient` table (verification, tokens, caps); add delivery status to `AlertLog`; keep SQLite, in WAL mode. |
| First step before going public | **Set `ADMIN_PASSWORD`**, which locks the private JSON API (`/subscribe`, `/subscriptions/…`, `/pairings`, `/check`, `/report`, `/docs`). |

## What exists now

- **Public dashboard** at `/` ([what it shows](dashboard.md)): static files, no
  build step.
- **Public JSON** under `/api/public/` ([the endpoints](http-api.md)).
  Pydantic-typed. The module has no database access at all, which is what
  guarantees no subscriber data can appear in it.
- **Admin page** at `/admin` ([Admin](admin.md)): read-only, recipients masked,
  404 unless `ADMIN_PASSWORD` is set.

## Public pages and admin pages

The split is by **who the data belongs to**:

| Surface | Audience | Contents | Auth |
|---|---|---|---|
| `/`, `/static/*`, `/api/public/*` | anyone | Space weather and model output only. Never a recipient, token, address of a subscription or log row. | none |
| `/subscribe`, `/confirm/<token>`, `/manage/<token>`, `/unsubscribe/<token>` (phase 3) | a subscriber | Only that person's own subscriptions, reached by a secret link sent to their address. | possession of the link |
| `/sms/inbound` | Twilio | Inbound SMS webhook. | Twilio signature |
| `/admin`, `/api/admin/*` | the host | Everything about the instance, with recipients masked on screen. | admin password |
| the private API: `/subscribe`, `/unsubscribe/{recipient}`, `/subscriptions/{recipient}`, `/pairings`, `/check`, `/report`, `/health`, `/docs`, `/openapi.json` | the host | Includes recipients and inReach tokens. | admin password when `ADMIN_PASSWORD` is set, **else none**; `/health` then answers strangers only `{"status": "ok"}` |

Rules that keep the split honest:

1. The public module (`public_api.py`, `grid.py`) never imports the database.
   A test enforces it. Aggregates derived from subscribers (for example "42
   people are subscribed") go through a deliberately written function with its
   own test, never a query in the public module.
2. A subscriber is identified by a random token in a link, never by their phone
   or email in a URL. The private `GET /subscriptions/{recipient}` lets anyone who
   knows a phone number list that person's locations; that shape must not
   become public.
3. Every admin route hangs off one router with the auth dependency, so a new
   route cannot forget it. A test enforces that too.

## Admin authentication

**Recommendation: HTTP Basic auth against one password in `.env`
(`ADMIN_PASSWORD`, user name `admin`), disabled when the password is unset.** This
is what is built.

Why this and not something richer:

- A self-hosted instance has one admin. There are no accounts to manage, no
  user table, no session store, no password-reset flow.
- The browser handles the prompt and re-sends the credentials with the page's
  own requests, so the admin page needs no login form and no cookie.
- The secret lives where every other secret of this app lives (`.env`, mode
  600), and a self-hoster configures it the same way as Twilio or SMTP.
- It fails closed: no password, no admin page (404, not a login prompt).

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
  while the admin API is read-only. **Before any admin endpoint changes state**
  (phase 2), require a custom header (for example `X-Requested-With`) on every
  non-GET request and check `Origin`; a cross-site form cannot set the header.

Alternatives considered:

| Option | Verdict |
|---|---|
| Tailscale only (no app auth; bind admin to the tailnet, or trust `tailscale serve` identity headers) | Good second layer, and the recommended way to *reach* the page. Not enough alone: a self-hoster without Tailscale would have an open admin page. |
| Cloudflare Access in front of `/admin` | Free for a few users and gives SSO and 2FA. Worth adding **if** the owner wants the admin page reachable from the public hostname. Depends on Cloudflare, so it cannot be the app's only mechanism. |
| Session login form (password → signed cookie) | Nicer logout and CSRF story, more code. Reasonable upgrade in phase 2 if Basic auth's prompt becomes annoying. |
| OAuth / passkeys | Too much machinery for one admin on a Pi. |

## Public sign-up and unsubscribe

**Recommendation: open sign-up for email only, with double opt-in.**

Flow:

1. A visitor picks a point on the map (or searches), a threshold, and enters an
   email address. `POST /api/public/subscriptions`.
2. The server stores a **pending** subscription and emails a confirmation link
   (`/confirm/<token>`, valid 24 hours). The response is the same whether or
   not the address is already known, so the form cannot be used to test who is
   subscribed.
3. Opening the link activates the subscription. Nothing is ever sent to an
   address that did not confirm, apart from that one confirmation email.
4. Every alert email carries an unsubscribe link (`/unsubscribe/<token>`) and
   a `List-Unsubscribe` header, and a manage link (`/manage/<token>`) for
   changing the threshold or locations. Tokens are random, per recipient,
   stored hashed.
5. Unsubscribing deletes the recipient's address (see
   [Data model](#what-must-change-in-the-data-model)).

Why email only:

- **Email is free.** A sign-up that turns out to be abuse costs nothing.
- **Each SMS costs money** and each inReach message costs the device owner
  money. An open form that can cause paid sends to a number someone typed is an
  invitation to abuse. SMS and inReach subscriptions stay admin-created
  (phase 2 gives the admin a form for it). If the owner wants public SMS later,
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
| **Burning the upstream allowance** (Open-Meteo, Nominatim) | Built: `/point`, `/tonight`, `/nearby` and `/locate` are cached and have server-wide per-minute and per-day budgets; grid requests are paced. |
| **Bots hammering the form** | Per-IP rate limit at the edge (Cloudflare: a free rate-limiting rule on `/api/public/subscriptions`); a honeypot field; add Cloudflare Turnstile only if bots actually show up. |

The app's budgets are deliberately **server-wide, not per visitor**. What they
protect is this server's allowance with its upstreams, and visitors are cheap
to fake. Per-visitor fairness is the edge proxy's job; behind a tunnel the app
only sees the proxy's address unless it is told to trust a forwarded header.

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
| Custom domain (aurora.mineau.net) | **No.** Funnel serves only the `*.ts.net` name; a CNAME to it fails TLS. | Yes | Yes |
| Cost | Free | Free | ~$4–6 a month |
| Inbound ports on the home router | None | None | None (the Pi dials out to the VPS over WireGuard or Tailscale) |
| Hides the home IP | Yes | Yes | Yes |
| Path allowlist (publish `/` but not `/admin`) | No: a port is public or it is not | Yes, in the tunnel's ingress rules | Yes, in Caddy or nginx |
| Edge caching and rate limiting | No | Yes, free tier | Do it yourself |
| DDoS absorption | Limited, bandwidth-capped | Yes | The VPS takes it |
| Extra thing to run | Nothing (Tailscale is already on the Pi) | `cloudflared` on the Pi (arm64 package) | A server to patch, plus a tunnel |
| Dependency | Tailscale | Cloudflare terminates TLS and sees the traffic; mineau.net's DNS must be on Cloudflare | A VPS provider |

**Recommendation: Cloudflare Tunnel.**

- It is the only free option that serves the custom domain.
- It can publish exactly the public paths and leave everything else
  unreachable from the internet, which is the main safety property wanted
  here.
- The dashboard's JSON already sends `Cache-Control` headers. With a cache rule
  for `/api/public/*`, a popular night is served mostly from Cloudflare's edge
  and the Pi sees a trickle.
- The cost is a dependency on Cloudflare, which must run DNS for the whole zone
  (the free plan cannot take over one subdomain). mineau.net's already is there.

Keep **Tailscale for the admin**: `/admin` stays off the tunnel and is opened
over the tailnet, as the private JSON API is.

Tailscale Funnel remains fine for what the deploy guide already uses it for (a
webhook URL for Twilio) and for a self-hoster who is happy with a `ts.net`
address. The VPS route is the choice for a self-hoster who will not use
Cloudflare; the app does not care which is in front of it.

Ingress sketch (phase 1; `cloudflared` config, not applied anywhere yet):

```yaml
ingress:
  - hostname: aurora.mineau.net
    path: ^/($|static/|api/public/|sms/inbound$)
    service: http://localhost:8002
  - service: http_status:404
```

The path rule is the second lock. The first must be in the app (next section),
because anything that can reach `localhost:8002` bypasses the tunnel's rules.

### Before the first public request

The app has the locks: `ADMIN_PASSWORD` for the private API, signature checks on
the Twilio webhook, a Content-Security-Policy on both pages, and SQLite in WAL
mode. **Required before exposure**:

1. Set `ADMIN_PASSWORD`.
2. Do not set `TWILIO_VALIDATE_SIGNATURE=false`, and check that signatures are
   verified against the public `https://` URL, not the tunnel's internal one.
3. Run uvicorn with `--proxy-headers` and trust only the tunnel, so logs show
   real client addresses.
4. Open both pages in a browser and look for anything the policy blocks.
5. Decide the map tile source (see decisions): OpenStreetMap's own tile servers
   are for light use.

## What must change in the data model

Today: `Subscription(channel, recipient, address, lat, lon, threshold, active,
…)`, with the recipient string repeated on every row; `AlertLog`;
`Observation`; `InReachConversation`. No migrations framework: each change is
an idempotent step in `db._migrate`.

Proposed, in the order needed:

1. **`Recipient` table** (phase 3): `id, channel, address, verified_at,
   manage_token_hash, created_at, source ("admin" | "public"), blocked,
   last_alerted_at`. `Subscription` gains `recipient_id`. This is where
   verification, the unsubscribe token, the per-recipient location cap and the
   per-recipient send cap (today computed from `Subscription.last_alerted_at`)
   live. Admin-created
   recipients are inserted as verified. Migration: one `Recipient` per distinct
   `(channel, recipient)` in `subscriptions`, then backfill `recipient_id`;
   keep the old column until every reader has moved.
2. **Pending state**: `Subscription.status` (`pending | active | paused`)
   replacing the `active` boolean, plus `confirm_token_hash` and
   `confirm_expires_at` on `Recipient`. Pending rows are deleted on expiry.
3. **Delivery outcome on `AlertLog`** (phase 2): `delivery_status`
   (`sent | collect_only | failed`), `delivery_error`, `channel`. Today a
   failed send is logged as `alerted=False` and shows only in the server log,
   so the admin page cannot show failures yet.
4. **Deletion**: unsubscribing a public recipient deletes the `Recipient` row
   and nulls `Observation.recipient` / `phone` on their reports, keeping the
   anonymous `(lat, lon, time, saw_aurora)` label for calibration. Today rows
   are only deactivated (which is right for SMS STOP/START, and should stay
   for admin-created SMS).
5. **Tokens are stored hashed** (SHA-256 of a 32-byte random token is enough;
   they are not passwords). A database leak then exposes no working links.
6. **Admin audit log** (phase 2): `id, at, action, detail`, written by every
   state-changing admin action.

Not needed: user accounts, a sessions table, or a move off SQLite. The grid and
all dashboard caches are in memory by design (one process); only cell
elevations are kept on disk.

Location precision is worth a decision: a public subscriber's coordinates are
personal data. Storing them rounded to 0.1° (about 10 km, the same rounding the
point check uses) loses almost nothing for cloud or aurora and means the
database never holds anyone's house.

## Build order

The phases, each shippable on its own, are in the
[roadmap](roadmap.md#web-service-auroramineaunet): go public read-only, then
admin actions, then public email sign-up. The last two can swap if public
sign-up matters more than admin comfort. Sign-up needs working SMTP with a
sending domain that has SPF and DKIM: confirmation emails from a personal Gmail
would land in spam and risk the account.

## Decisions for the owner

1. **Is the admin page reachable only over Tailscale** (recommended), or also
   at aurora.mineau.net/admin behind Cloudflare Access?
2. **Public sign-up: open to anyone, or invite-only?** And is email-only
   acceptable for the public, with SMS and inReach admin-created?
3. **Which mailbox sends public email?** Confirmation and alert emails to
   strangers want an address at mineau.net with SPF and DKIM, not a personal
   Gmail.
4. **Caps to start with**: active subscriptions (at most what the
   [Open-Meteo allowance](self-hosting.md#6-know-the-limits) carries), locations
   per recipient (5), confirmation emails per day (50).
5. **Map area.** The default grid covers North America (27.5–70°N,
   167.5–52.5°W, 391 cells). Wider coverage costs proportionally more
   Open-Meteo calls; the cap is 1,000 cells.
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
