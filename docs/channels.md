# Channels

Each channel is optional. One that is not configured is collect-only: its
alerts are logged as "would have sent" and nothing leaves the server. Every
channel sends the same one-line alert, and a Y/N reply on any of them is
recorded as an observation. A [notification](#notifications-from-the-site)
has the same line with two buttons in place of the reply.

| Channel | Cost | Recipient | Replies come back by |
|---|---|---|---|
| `email` | Free | An email address | IMAP poll of the aurora mailbox |
| `sms` | Per text (Twilio) | An E.164 phone number | Twilio webhook `POST /sms/inbound` |
| `inreach` | Counts against the device's Garmin plan | A Garmin conversation | IMAP poll of the aurora mailbox |
| `push` | Free | The phones and browsers of an email member | The notification's buttons, or the page a tap opens |

## Email

The free channel. Alerts go out over SMTP from a mailbox you own, and replies
come back to it.

1. Use a dedicated mailbox. For Gmail: turn on 2-step verification, then create
   an app password (Google Account → Security → App passwords).
2. Set `SMTP_HOST=smtp.gmail.com`, `SMTP_USER` and `SMTP_PASSWORD` (the app
   password). To read replies, set `IMAP_HOST=imap.gmail.com`, `IMAP_USER` and
   `IMAP_PASSWORD` to the same account. Restart the server.
3. Subscribe with `{"channel": "email", "recipient": "friend@example.com", ...}`.

Each alert is a one-line email titled "Aurora alert". When the subscriber
replies starting with Y or N, the mailbox poller records it as an observation
linked to their latest alert. Mail from anyone who is not a subscriber is left
alone.

Anyone can write any address into a mail as its sender, so a reply counts only
when your mail provider confirmed it: the provider checks each mail it takes in
and writes the result into an `Authentication-Results` header. OpenNight asks
for `dmarc=pass` there. So:

- Use a provider that writes this header on every mail it takes in, with a DMARC
  result under the same server name as its topmost one. With a provider that
  writes none, real replies do not count, but a forged one can: then leave
  `IMAP_HOST` blank. Only Fastmail's header was tried.
- A subscriber whose own domain has no DMARC record cannot answer by email. A
  reply that was forwarded on its way may be refused too.
- The provider confirms the domain, not the person in front of the `@`.

A reply that was not confirmed is marked read, and the server's log says so. The
subscriber is not told; the member page and the buttons of a notification take
their answer too.

With the member page on (`PUBLIC_BASE_URL`), a line under the alert has a link
that [stops the emails](alerts.md#stopping), and the mail carries the
`List-Unsubscribe` headers from which many mail programs make an "unsubscribe"
button of their own. That button needs `PUBLIC_BASE_URL` to be `https://` and
reachable from the internet.

## Notifications from the site

Free, and on the phone's lock screen. A member of the
[member page](alerts.md#changing-your-alerts) turns them on there, on each
phone or browser, and an alert for one of their places then goes out as the
email and shows on those devices right after it, or on the devices alone for a
place with its email off. It is not a kind of
subscription: `/subscribe` refuses `"channel": "push"`.

They need the member page (`PUBLIC_BASE_URL`, over `https://`) and a key pair
of this server's own, which signs every notification:

```bash
opennight push-keys
```

prints the `VAPID_PRIVATE_KEY` and `VAPID_PUBLIC_KEY` lines for `.env`. Add
`VAPID_SUBJECT`, how a push service reaches you about them
(`mailto:you@example.net`, or an `https://` address), and restart. Keep the
pair. With a new one every phone's notifications stop, and each member has to
remove the device on the page and turn notifications on again. Without the
three settings the page offers no notifications.

How it works:

- The browser's push service (Google's for Chrome, Apple's for Safari,
  Mozilla's, Microsoft's) gives the page an address for that device. The
  server keeps it and sends each alert there, encrypted for that device. It
  sends to those four services only, checks the address again at each send,
  and follows no redirect, so a made-up address cannot point it at a machine
  on your own network.
- A push service only says that it took the message. The page's service
  worker (`/static/sw.js`) tells the server when the phone has shown it, and
  the [admin page](admin.md) lists that beside the alert.
- The notification ends "Saw it? Answer yes or no." Where the phone shows
  buttons it has two, "Saw it" and "Looked, didn't see it". A tap on the
  notification opens the page with those two and "Didn't look", which stores
  nothing. An answer counts like a Y or N reply, for 24 hours after the alert,
  and needs no sign-in: the notification carries a one-time key for it.
- A phone keeps a notification, and the dot on the app's icon, until it is
  tapped or swiped away. So opening the site clears its notifications, and
  the thanks for an answer goes by itself after a few seconds. An alert
  cleared that way is still answered by a report on the member page, or by a
  reply to its email where the host [reads replies](#email).
- A phone that is off gets the alert if it comes back within two hours. A
  device whose push service says it is gone (the app was removed, its data
  cleared) is not tried again, and the page lists it as stopped.
- The alert counts as sent when the notification or the email went. The admin
  page names the one that did not. `NTFY_URL` hears of a notification that
  failed only when the email failed too.
- "Sign out" on the member page ends the notifications of that browser. The
  undo of an [email change](service-design.md#member-sign-in) ends them on
  every device of the member, since whoever made the change may have added a
  phone of their own; the member turns them on again on theirs. A device that
  was removed comes back only with "Turn on for this device" on that device.
- Each place has an "App" and an "Email" button on the member page, and one of
  the two stays on. With Email off the alert goes to the devices alone, and by
  email only when no device took it or none is left. A push service that took
  an alert does not say whether the phone was off, so such an alert can be
  missed: with Email on, the mail is still there.

What to know about phones:

- Android: Chrome and the other browsers there show notifications whether or
  not the site is installed as an app.
- iPhone and iPad: only from the app on the Home Screen (the Share button,
  then "Add to Home Screen"), on iOS 16.4 or later. In a browser tab the page
  says so and offers no button.
- A phone's sleep or Do Not Disturb mode silences a notification, as it does
  a text.

## SMS (Twilio)

1. Sign up at [twilio.com](https://twilio.com) and get a phone number (a trial
   account can text verified numbers for free).
2. Copy the Account SID, Auth Token and the number into `TWILIO_ACCOUNT_SID`,
   `TWILIO_AUTH_TOKEN` and `TWILIO_FROM_NUMBER`. Restart the server. The number
   is written like `+12125551234`; with anything else there, SMS stays
   collect-only and the server's log says so at the start.
3. Subscribe with `{"phone": "+12125551234", ...}` (or
   `{"channel": "sms", "recipient": "+12125551234", ...}`).

For one-tap Y/N replies, Twilio must be able to reach `POST /sms/inbound` from
the internet: in the Twilio console, set the number's **A message comes in**
webhook to `https://<your public address>/sms/inbound` (POST). Only requests
signed by Twilio are accepted (`TWILIO_VALIDATE_SIGNATURE`, on by default).
The [Pi guide](deploy-raspberry-pi.md) shows how with Tailscale Funnel. With
Docker behind a proxy, set `FORWARDED_ALLOW_IPS` too
([Configuration](configuration.md)), or every reply gets a 403.

Texting groups of people in the US needs Twilio's A2P 10DLC registration.

## Garmin inReach

For trips out of cell range. Garmin gives an inReach no phone number or email
address, but every email from the device or the Garmin Messenger app carries a
reply link, `https://inreachlink.com/<token>`, and OpenNight replies through
Garmin's reply page for that link. The token changes with every message; the
conversation behind it (device ↔ aurora mailbox) does not, so OpenNight stores the
conversation and keeps its newest token up to date.

Setup, once:

1. Create a mailbox for OpenNight (any IMAP account; a dedicated one is best). Set
   `INREACH_REPLY_ADDRESS` to its address and the `IMAP_*` variables to its
   login. Restart the server.
2. From the inReach or the Garmin Messenger app, send any message (e.g.
   "pair") to that address.
3. Within `IMAP_POLL_SECONDS` OpenNight reads the link, finds the conversation on
   Garmin's reply page, logs `inReach pairing request: conversation ...` and
   lists it under "Pending inReach pairings" on the [admin page](admin.md#pairing-an-inreach)
   and at [`GET /pairings`](http-api.md#pending-inreach-pairings).
4. On the admin page, signed in as the admin, type the place beside the
   conversation and press "Subscribe". Then press "Send a test (1 message)"
   and see it arrive on the device.

Without the admin's sign-in, or without IMAP (open the email yourself and copy
the `inreachlink.com` link), subscribe with
[`POST /subscribe`](http-api.md): `{"channel": "inreach", "recipient": "<that token or link>", ...}`.

Keep the mailbox polled while you travel: every message you send from the
device refreshes the conversation's newest token, and alerts reply to the most
recent message. While Garmin's page is down, a message OpenNight cannot place stays
unread and is tried again at the next polls, for up to a week if the page
answers with an error.

Each message an inReach receives counts against its Garmin plan, so OpenNight
sends at most one alert per subscription per `ALERT_COOLDOWN_HOURS` and one per
recipient per `RECIPIENT_ALERT_GAP_HOURS`, never sends confirmations back, and
retries a send at most once, only when it cannot have been delivered. Reply
**Y** or **N** from the device after an alert to log whether you saw it.

:::{warning}
Garmin's reply page is undocumented and is read by scraping, so it may change
without notice. A failed send is logged with Garmin's response (and posted to
`NTFY_URL` if set). Before each trip, send a test from the admin page
("Send a test (1 message)" beside the device's place) and see it arrive.
:::

## Failure notices

Set `NTFY_URL` to an [ntfy](https://ntfy.sh) topic (keep the topic name secret)
and every alert that fails to send posts a one-line notice there, with the
recipient masked to its last four characters. The [admin page](admin.md) lists
the failed alert with its reason whether `NTFY_URL` is set or not.

A check that cannot score a place sends no alert: NOAA is down, or one of its
feeds has stopped updating. After three checks in a row that scored no place
at all, one notice goes to the same topic, and one more when a check scores
again. The count is kept in memory, so a restart during an outage starts it
again.
