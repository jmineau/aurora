# Service design: from one server to aurora.mineau.net

How Aurora grows from today's single-user alert server into a hosted service
with a public dashboard, self-service alerts and an admin page, while staying
something another person can run on their own Pi.

Status: phase 0 is built (see [What exists now](#what-exists-now)). Everything
after it is a proposal. Decisions that are the owner's are collected in
[Decisions for the owner](#decisions-for-the-owner).

## Summary of recommendations

| Question | Recommendation |
|---|---|
| How is the Pi exposed? | **Cloudflare Tunnel**, with only the public paths routed. |
| Admin authentication | **HTTP Basic auth with one password** (`ADMIN_PASSWORD`), off unless set, and `/admin` **not** routed through the public tunnel: reach it over Tailscale. |
| Public sign-up | **Email only, double opt-in**, with a signed unsubscribe link in every alert. SMS and inReach stay admin-created. |
| Abuse limits | Edge rate limits per visitor, plus server-wide budgets in the app for anything that costs an upstream call or sends a message. |
| Data model | Add a `Recipient` table (verification, tokens, caps); add delivery status to `AlertLog`; keep SQLite, in WAL mode. |
| First step before going public | **Lock the existing unauthenticated endpoints** (`/subscribe`, `/subscriptions/…`, `/pairings`, `/check`, `/report`, `/docs`). They were designed for a private tailnet. |

## What exists now

Phase 0, on branch `claude/frosty-williams-2cb76e`:

- **Public dashboard** at `/`: a Leaflet map with the visibility grid, the
  auroral oval, switchable layers (visibility, aurora in view, cloud,
  darkness), current Kp and its three-day history and NOAA forecast, a list of
  the best cells, click / search / my-location for a full score at one point,
  shareable links, light and dark themes. Static files, no build step.
- **Public JSON** under `/api/public/`: `conditions`, `grid`, `oval`, `point`,
  `kp-outlook`, `locate`. Pydantic-typed. The module has no database access at
  all, which is what guarantees no subscriber data can appear in it.
- **Admin page** at `/admin` with `/api/admin/overview`: health, channels,
  subscriptions (recipients masked), pending inReach pairings, recent alerts.
  Read-only. Answers 404 unless `ADMIN_PASSWORD` is set.

Nothing is exposed publicly yet, and the existing API is unchanged.

## Public pages and admin pages

The split is by **who the data belongs to**:

| Surface | Audience | Contents | Auth |
|---|---|---|---|
| `/`, `/static/*`, `/api/public/*` | anyone | Space weather and model output only. Never a recipient, token, address of a subscription or log row. | none |
| `/subscribe`, `/confirm/<token>`, `/manage/<token>`, `/unsubscribe/<token>` (phase 3) | a subscriber | Only that person's own subscriptions, reached by a secret link sent to their address. | possession of the link |
| `/sms/inbound` | Twilio | Inbound SMS webhook. | Twilio signature |
| `/admin`, `/api/admin/*` | the host | Everything about the instance, with recipients masked on screen. | admin password |
| today's `/subscribe`, `/unsubscribe/{recipient}`, `/subscriptions/{recipient}`, `/pairings`, `/check`, `/report`, `/health`, `/docs`, `/openapi.json` | the host (today: anyone on the tailnet) | Includes recipients and inReach tokens. | **none today**: must move behind admin auth before exposure |

Rules that keep the split honest:

1. The public module (`public_api.py`, `grid.py`) never imports the database.
   A test enforces it. Aggregates derived from subscribers (for example "42
   people are subscribed") go through a deliberately written function with its
   own test, never a query in the public module.
2. A subscriber is identified by a random token in a link, never by their phone
   or email in a URL. Today's `GET /subscriptions/{recipient}` lets anyone who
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
| **Filling the database or the check cycle** | At most 5 active locations per recipient; a per-instance cap on active subscriptions (start at 200, see scaling below); a cap on pending rows. |
| **Burning the upstream allowance** (Open-Meteo, Nominatim) | Already built for the dashboard: `/point` and `/locate` are cached and have server-wide per-minute and per-day budgets; grid requests are paced. |
| **Bots hammering the form** | Per-IP rate limit at the edge (Cloudflare: a free rate-limiting rule on `/api/public/subscriptions`); a honeypot field; add Cloudflare Turnstile only if bots actually show up. |

The app's budgets are deliberately **server-wide, not per visitor**. What they
protect is this server's allowance with its upstreams, and visitors are cheap
to fake. Per-visitor fairness is the edge proxy's job; behind a tunnel the app
only sees the proxy's address unless it is told to trust a forwarded header.

### The scaling limit that matters

Each subscription costs about three Open-Meteo calls per check cycle (weather
is two coordinates, plus AOD). Open-Meteo's free API allows 600 calls a minute,
5,000 an hour and 10,000 a day per IP, counting every coordinate. (The per-minute figure and the
per-coordinate counting are confirmed by the API's `X-RateLimit-*` response
headers; the hourly and daily figures are Open-Meteo's published free-tier
terms and should be re-checked.) At a
15-minute interval that is ~290 calls per subscription per day, so **the free
tier supports roughly 30 subscriptions as the checker works today**, less what
the dashboard uses (the default map grid uses ~3,200 a day; point checks are
capped at 250 a day and nearby searches at 10, up to 3,500 calls together).

*(Phase 4 is built, 2026-12-09, with a 1 h cache: ~72 calls per subscription
per day. The paragraphs here describe the state before it.)*

This, not the Pi's CPU, is the first wall. Phase 4 removes it: weather is
hourly, so fetch each location's 48-hour forecast once every few hours instead
of every cycle (the map grid already works this way), and batch coordinates.
That brings a subscription to ~16 calls a day, or about 500 subscriptions on
the free tier. Until then keep the subscription cap low.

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
- The cost is a dependency on Cloudflare and moving mineau.net's nameservers to
  it (the free plan needs the whole zone; it cannot take over one subdomain).

Keep **Tailscale for the admin**: `/admin` stays off the tunnel and is opened
at `http://m-pi:8002/admin` over the tailnet, as the JSON API is today.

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

The existing API was built for a private network. These are **required before
exposure**, and are phase 1:

1. *(Done 2026-12-09, switched by `ADMIN_PASSWORD` rather than a new
   `PUBLIC_BASE_URL`; items 4 and 5 are done too.)*
   **Put the legacy endpoints behind the admin dependency**: `POST /subscribe`,
   `DELETE /unsubscribe/{recipient}`, `GET /subscriptions/{recipient}`,
   `GET /pairings` (returns inReach tokens), `GET /check` (uncached upstream
   calls), `POST /report`, and the OpenAPI pages. Suggested switch: a
   `PUBLIC_BASE_URL` setting; when it is set the server is "public" and these
   require admin credentials. `/health` shrinks to `{"status": "ok"}` for
   unauthenticated callers.
2. `TWILIO_VALIDATE_SIGNATURE=true` (already an open item in the roadmap), and
   make sure signature validation uses the public URL, not the tunnel's
   internal one.
3. Run uvicorn with `--proxy-headers` and trust only the tunnel, so logs show
   real client addresses.
4. Add a Content-Security-Policy for the two pages (scripts from self and
   unpkg, tiles from OpenStreetMap). Not added yet because it must be checked
   in a real browser.
5. SQLite in WAL mode, so page reads do not wait on the check cycle's writes.
6. Decide the map tile source (see decisions): OpenStreetMap's own tile servers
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
   **per-recipient send cap** (already on the roadmap) live. Admin-created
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

## Phased build order

Each phase is shippable on its own and leaves the alert pipeline working.

**Phase 0: read-only dashboard and admin skeleton.** Done on this branch.
Not exposed.

**Phase 1: go public, read-only.** Lock the legacy endpoints (above); proxy
headers; CSP; WAL; install `cloudflared` with the path allowlist; cache rule
for `/api/public/*`; point aurora.mineau.net at the tunnel. Outcome: the
dashboard is live at aurora.mineau.net; nothing that touches subscriber data
is reachable from the internet. Needs the owner for DNS and `sudo`.

**Phase 2: admin actions.** Create and deactivate subscriptions, finish an
inReach pairing by row id (no token on screen), send a test message, reload a
calibration. CSRF header check, audit log, delivery status on `AlertLog`.
Outcome: the host no longer needs `curl`.

**Phase 3: public email sign-up.** `Recipient` table, double opt-in, manage
and unsubscribe links, caps, privacy page. Requires working SMTP with a
sending domain that has SPF and DKIM (confirmation emails from a personal
Gmail will land in spam and risk the account). Outcome: strangers can subscribe
themselves, safely.

**Phase 4: scale the checker.** Hourly weather cache and batched fetches for
subscriptions (the pattern `grid.py` uses), so the free upstream tier carries
hundreds of subscriptions. Then the roadmap's "worth the drive" work can reuse
the same grid at higher resolution for a "where to go tonight" map.

**Phase 5: self-hosting kit.** A `Dockerfile` and compose file, a short
"run your own" guide covering all three exposure options, instance settings
(`INSTANCE_NAME`, default map box, contact address), and a licence.

Phases 2 and 3 can swap if public sign-up matters more than admin comfort.
Phase 4 must come before the subscription cap is raised.

## Decisions for the owner

1. **DNS: move mineau.net's nameservers to Cloudflare?** Required for the
   recommended tunnel. If not, the alternative that keeps the custom domain is
   a small VPS (~$5 a month).
2. **Is the admin page reachable only over Tailscale** (recommended), or also
   at aurora.mineau.net/admin behind Cloudflare Access?
3. **Public sign-up: open to anyone, or invite-only?** And is email-only
   acceptable for the public, with SMS and inReach admin-created?
4. **Which mailbox sends public email?** Confirmation and alert emails to
   strangers want an address at mineau.net with SPF and DKIM, not a personal
   Gmail.
5. **Caps to start with**: active subscriptions (suggested 200 after phase 4,
   25 before), locations per recipient (5), confirmation emails per day (50).
6. **Map area.** The default grid covers North America (27.5–70°N,
   167.5–52.5°W, 391 cells). Wider coverage costs proportionally more
   Open-Meteo calls; the cap is 1,000 cells.
7. **Map tiles.** The prototype uses OpenStreetMap's public tile servers,
   which are meant for light use. For a public site choose a provider with
   terms that fit (several have free tiers) or self-host tiles.
8. **Privacy**: store subscriber coordinates rounded to 0.1°? Delete the
   address on unsubscribe (recommended)? How long to keep `AlertLog` rows tied
   to a subscription?
9. **What may the public page show about the community**, if anything: a count
   of subscribers, recent "saw it" reports as anonymous dots? Nothing of the
   kind is shown today.
10. **Licence**, if others are to self-host it. The repository has none yet.
11. **Is "tonight" a product?** The dashboard shows NOAA's three-day Kp
    forecast for planning, but every score is a nowcast. A forecast score is
    the roadmap's open "nowcast, not forecast" item, and a public page will
    make people ask for it.
