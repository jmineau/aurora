# Admin page and access

## Turning it on

The admin page is off, and every admin URL answers 404, until it has a way
in: `ADMIN_PASSWORD`, or `ADMIN_EMAIL` together with the member page
([below](#opening-it-with-your-own-sign-in)). Set a long random password in
`.env` and restart:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
```

```ini
ADMIN_PASSWORD=<what that printed>
```

The browser then asks for the user name `admin` and that password (HTTP Basic
auth), and `/admin` shows service health, [calibration](#calibration), channel
status, subscriptions with their
email address or phone number, pending inReach pairings and recent alerts. With the password alone
it is read-only.

"Recent alerts" lists the alerts the server tried to send, newest first, with
who it was for and what became of it: sent, collect-only (the channel is not
configured, so it was only logged), or failed, with the reason the provider
gave. A failed one may not have reached anyone: a send that timed out can
still have gone out, so look before sending anything by hand. Its place still
waits out the [cooldown](alerts.md#how-often-you-hear-from-it). An alert from before this column
existed shows no state.

An alert for a member with
[notifications](channels.md#notifications-from-the-site) on goes to their
phones and as an email, or to the phones alone for a place with its email off.
It is "sent" when either went, and the reason beside it names one that was
tried and did not go ("notification: …" or "email: …"). "notification
sent" means a push service took it; "notification shown" means the phone said
it showed it.

"Subscriptions" names the channels each place uses now. For a member's place
that is "Email", "App" (notifications) or both, as on their own page: a place
with its email off still shows "Email" while its member has no device to
notify, because its alerts then go by email. The channel table counts the
active places that use each channel, so a place with both counts twice, and
its `push` row also counts the devices that get notifications.

## Calibration

The section shows how far the labels have come and what they say about the
[model](calibration.md). It fits the labels anew each time the page loads and
changes nothing: `opennight calibrate` is still what writes a fit.

- **Saw aurora, Saw nothing**: labels so far, out of the ten of each kind that
  `opennight calibrate` needs. "Waiting" counts reports with a
  place but no conditions yet, which the fit skips. A report made in daylight waits for good.
- **Score on the nights people reported**: one dot per label, at the score the
  model in use gives that night's conditions, as if it was fully dark. With a good model the two rows sit
  apart.
- **Weights**: the ones in use, and what a fit to today's labels would make them.
- With ten of each kind: the cross-validated Brier score, beside that of always
  answering the average, and the AUC; and how often the aurora was seen when the fit
  gave a certain chance. That last plot uses the labels the fit was made from,
  so it flatters the fit.

## Opening it with your own sign-in

If you get alerts from your own instance by email, you can open the admin page
without typing the password. Set your address, with the
[member page](alerts.md#changing-your-alerts) on:

```ini
PUBLIC_BASE_URL=https://aurora.example.net
ADMIN_EMAIL=you@example.net
```

After you sign in at `/account`, the page shows an "Admin" link. The admin page
then loads with the sign-in that browser already holds. Anyone else who opens
`/admin` gets the empty page and no data.

- Whoever can read that mailbox can open the admin page, by asking for a
  sign-in code. A mail already in the mailbox opens nothing: a code works for
  15 minutes and once. The page has every subscriber's email
  address or phone number and place, and the last inReach messages, and with this sign-in it
  can [invite a person](#inviting-a-person) and
  [pair or test an inReach](#pairing-an-inreach).
- The sign-in does not open the private JSON API below. That takes the
  password, so set `ADMIN_PASSWORD` as well before the server is reachable from
  the internet.
- A browser keeps a sign-in per address. So the "Admin" link works where
  `/account` and `/admin` are served under the same name. If you keep `/admin`
  off the public name ([below](#putting-it-on-the-internet)), the link there
  leads nowhere: open `/account` under the private name and sign in there
  with a code, or use the password.
- If you change your own address on `/account`, change `ADMIN_EMAIL` to match
  and restart, or the "Admin" link goes away.

## Inviting a person

Signed in as the admin (`ADMIN_EMAIL`), the page has an "Invite a person" form
that takes an email address. The address becomes a member with no places and
is mailed an invite: who added it (your `ADMIN_EMAIL`), the address of
`/account`, and what to do there. The person signs in with a mailed code, as
every member does, and [adds their own places](alerts.md#changing-your-alerts).
They get no alerts before that.

- The invite can only be used by someone who can open `/account`, so the
  member page has to be reachable for them (`PUBLIC_BASE_URL`).
- An address that was invited and has no place yet is mailed the invite again
  when you add it again. One that has places is refused.
- The form takes your sign-in, not the password, so it is not there when the
  page was opened with the password alone.
- Also refused: a closed account (`opennight photos bar`), an address a member
  moved their alerts away from while they can still undo that, and any
  address when the server has no SMTP settings. At most 10 invites go out a
  minute and 100 a day.
- If the invite cannot be sent, the page says so; the address is a member
  already, and adding it again sends the invite.

A person with no place does not show on the page: the tables list places.

Phone recipients, and an email address at a place you choose for them, are
still added with [`POST /subscribe`](http-api.md).

## Pairing an inReach

An inReach that has written to the aurora mailbox
([setup](channels.md#garmin-inreach)) shows under "Pending inReach pairings".
Signed in as the admin (`ADMIN_EMAIL`), each row there has two buttons; the
password alone does not show them.

- **Subscribe** starts alerts to that device for the place you type: a name, a
  plus code or `latitude,longitude`. The threshold is the default; nothing is
  sent to the device. A device that already gets alerts for a place is refused.
  The device then shows under "Subscriptions", with its conversation masked.
- **Send a test (1 message)** sends one short message to the device, before or
  after it is paired. It counts against the device's Garmin plan like any
  message, so at most 2 go out a minute and 10 a day. It is not an alert: no
  cooldown starts, and there is nothing to answer.
- If Garmin does not confirm the test, the page says so, with Garmin's answer.
  After a timeout the message may still have arrived, and it is not sent again.
- With `INREACH_REPLY_ADDRESS` unset nothing is sent, and the page says so.

## What the password locks

Setting `ADMIN_PASSWORD` also puts the private JSON API behind the same
credentials: `/subscribe`, `/unsubscribe/…`, `/subscriptions/…`, `/pairings`,
`/check`, `/report`, `/docs` and `/openapi.json`. Use `curl -u admin:PASSWORD`
with them. `/health` answers only `{"status": "ok"}` without credentials.

**Without a password those endpoints are open to anyone who can reach the
port**, including every subscriber's address. That is acceptable only on a
private network such as a tailnet. Set `ADMIN_PASSWORD` before anything else
can reach the server.

These are always open, password or not:

| Path | What it is |
|---|---|
| `/`, `/meteors`, `/sky`, `/comets`, `/gallery`, `/static/` | The dashboard, the meteor shower page, the sky chart, the comets page and the photo gallery |
| `/api/public/` | The dashboard's data (no subscriber data) |
| `/sms/inbound` | The Twilio webhook (refuses requests Twilio did not sign) |
| `/health` | `{"status": "ok"}` |

With `ADMIN_EMAIL` and the member page on, the `/admin` page itself is open
too. It holds no data: `/api/admin/` still needs the admin's sign-in or the
password.

## The member page is separate

`/account` and `/api/member/` are not behind the admin password. They are off
(404) unless `PUBLIC_BASE_URL` is set. With it set, the page itself and
`POST /api/member/code` are open, `POST /api/member/signin` needs the code
that was mailed, `POST /api/member/email/confirm` and `/undo` need the token
mailed to the new or the old address of an email change,
`/api/member/unsubscribe/<token>` needs the token from an alert email and can
only turn alerts off, `/api/member/push/shown` and
`/api/member/push/answer` need the one-time key a notification carried
and can only mark that alert as shown and answer it, and everything else
needs a subscriber's own sign-in token and shows only that subscriber's places
([how it works](service-design.md#member-sign-in)).

## Putting it on the internet

Basic auth sends the password with every request, so use the admin page only
over HTTPS or your private network. When you expose the server, publish only
the always-open paths above and reach `/admin` privately: that is the stricter
choice. If the admin page opens with your own sign-in (`ADMIN_EMAIL`), you can
publish `/admin` and `/api/admin/` as well and reach it from anywhere; then
whoever can read your mailbox can open it from anywhere too. Never publish the
private JSON API. The
[self-hosting guide](self-hosting.md#5-let-people-in) compares the ways to do
that, and [Service design](service-design.md) has the reasoning.
