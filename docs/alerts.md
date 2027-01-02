# Alerts

A subscription is a place, a threshold and a way to reach you. Every check
cycle (30 minutes by default) the server scores each place; when the score
clears the threshold and it is dark there, you get one short message.

## The alert

```text
OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

The same line goes to every channel. It always fits a single SMS segment and a
single inReach message (at most 160 characters, plain GSM-7 text), and it
always ends with the reply prompt. A place name is written in plain
letters: Tromsø is "Tromso", Þingvellir "Thingvellir". A name in another
script, such as Cyrillic or Greek, is left out.

## Subscribing

On a server you run, subscriptions are created through the HTTP API (see
[`POST /subscribe`](http-api.md#subscribe)), for example:

```bash
curl -u admin:PASSWORD -X POST http://localhost:8000/subscribe \
  -H 'Content-Type: application/json' \
  -d '{"channel": "email", "recipient": "you@example.com", "locations": ["Logan, Utah"], "threshold": 30}'
```

- `locations` are place names, `"lat,lon"` strings or
  [plus codes](dashboard.md#things-to-know). Each becomes its own
  subscription.
- `threshold` is the minimum score (0 to 100) that triggers an alert. Good
  starting points: 25 at high latitudes, 40 at mid-latitudes. Once the server
  has a fitted [calibration](calibration.md), the score is a percent chance of
  seeing the aurora, so the threshold reads as "don't tell me unless I am at
  least this likely to see it".
- `channel` is `sms`, `email` or `inreach`. See [Channels](channels.md) for what
  each one needs.

## Changing your alerts

If the server's host has turned the member page on (`PUBLIC_BASE_URL`), email
subscribers can change their own alerts at `/account`. There is no password:

1. Press "My sky" on the dashboard, or open `/account`, and enter the address
   your alerts go to, or the one the host invited.
   If the server does not know the address you typed, the page says so.
2. A mail arrives with a code like `K7P-4XM`. Type it into the page. It works
   for 15 minutes; capitals and the hyphen do not matter.
3. That browser stays signed in, so the email does not need to be kept.

The page lists your places, each on one line with its last score, its
threshold, the channels its alerts come by and a switch that turns them off
or on. Click one, or its ring on the map, to change the threshold and the
channels; "More" has a nickname for the place, the [drive limit](#worth-the-drive) in hours of driving,
how near a [sighting](#when-someone-nearby-sees-it) must be for an alert, and
"Remove place". Each number has a slider and a box to type in. A change is
saved as soon as you make it. The lowest threshold is 1: at 0 a place alerts
as often as the cooldown allows, by day too. Only the host's own sign-in
([`ADMIN_EMAIL`](configuration.md)) can set less, to try an alert out. "Pause all alerts" under your places turns every
place off.

There are two channels, "Email" and, if the host has set up
[notifications](channels.md#notifications-from-the-site), "App": a
notification on your phone or computer.

- "+ App" on a place opens a pop-up. "Turn on for this device" there asks the
  phone or browser you are on to allow notifications. On an iPhone or iPad,
  add OpenNight to the Home Screen first and open it from there; the pop-up
  has the steps. App is then on for that place. Added from "Account and channels"
  instead, it is on for all your places.
- From then on each place has both buttons, and you choose which it uses. One
  of the two stays on: to get no alerts for a place, switch the place off.
- With Email off, an alert is still mailed when none of your devices could
  take it, or when you removed them all.
- "Account and channels" lists what you have set up, and which places use it. Under
  "App" are your devices, each with "Remove", "Turn on for this device" for
  one more, "Send me a test", which shows one on all of them, and "How to add
  the app". Under "Email" is your address; "Change address", above it in
  the same card, changes it. "Send me a test" there mails you one, up to five
  a day, and says when the mail server did not take it.

"Sign out", in the same card, ends the notifications of the browser you sign
out of. If you undo a change of your address, they end on all your devices:
add App again on each.

"+ Add a place", beside "My places", opens a box that takes a town, a street address, coordinates like
`41.92,-112.71` or a [plus code](dashboard.md#things-to-know), and
[suggests places as you type](dashboard.md#things-to-know). Its alerts
start at the default threshold. A nickname ("Home", "The cabin"), set under "More", stands
for the address on your pages, in the list for a report and in the
alerts. A page holds five places. "Remove place" takes a
place off the page and stops its alerts. The server keeps the sky it logged
there and your reports from it, and adding the same place again, typed the
same way, brings it back with its settings.

Beside "My observations", "Report a night" opens a form for a night you
looked, whether or not an alert came. Choose where you stood: one of your places (its alerts may be off), a site a
["worth the drive"](#worth-the-drive) alert sent you to in the last 7 days (the newest five are listed), or
"Somewhere else" and type the place (a town, coordinates like
`41.92,-112.71`, or a [plus code](dashboard.md#things-to-know) from Google Maps). The target beside the list ("Use my location") fills in where your device is now: one of your places when you are within about 500 m of it, else the coordinates, to about 100 m. Use it only while you are still where you looked from, and choose the alert in the list when one sent you there. When the device knows its location too roughly (worse than 5 km, or than 500 m with one of your places that near), nothing is filled in and the page asks you to choose or type the place. Then give the time you looked (local time at that place),
what you saw, and whether the sky where you looked was clear, partly cloudy or cloudy
("Not sure" stores no answer). The night can be any since 1940, except at a site an
alert sent you to. Nights you saw nothing
count as much as sightings. A report is refused when the sun was up at the
place. If the server's host keeps photos, the form takes
[one photo](#a-photo-of-the-night) too. It is sent after the report is saved;
if that fails, the report stays and the page says why. With a photo chosen, a box
under it [shows the photo to everyone](#a-photo-of-the-night) as soon as it is sent.

The list starts at "Choose" so that a night you drove for is not reported
under the place you drove from: that would pair what you saw with the sky you
left.

- **At one of your places** the report is linked to what the server logged
  about the sky there nearest that time, which is what the
  [calibration](calibration.md) learns from. When the server logged nothing for
  the place within 3 hours (it logs a place only while its alerts are on), or
  the night is more than 7 days ago, the report is saved as one from somewhere
  else. The server keeps one answer from you for each time it logged
  the place (every `CHECK_INTERVAL_MINUTES`): a later report for about the
  same time replaces it, and so does a Y or N reply that disagrees with it,
  when the alert was about the place itself at that time.
- **Where an alert sent you** the report counts for that alert, with the sky
  logged at the site when the alert was sent, the same as a Y or N reply to
  it. Give a time in the 12 hours after the alert. The newest answer for an
  alert replaces the earlier one.
- **Somewhere else** nothing was logged. The report is saved and shows as
  waiting until the server has looked the sky up in weather archives, which
  it tries once a day; the archives run some days behind. A second report for
  the same place in the same clock hour replaces the first: the archives are
  hourly.

A report that has a photo is not replaced by a new one, wherever it was made:
the page says so and nothing is saved. Open it under "Table" and use "Edit" to
change what you saw.

The map behind the page has a green ring at each of your places, and one dot per
place you reported from (your newest 1000 reports and replies). The list in the
"My observations" card chooses what a dot's color says: the strongest thing you
saw there, or how recent your latest report there is. Click a dot for the place's name, its number of reports and
a link to them. "Name this spot" there makes it one of your places, with its alerts
off, so that you can choose it by name for the next report. The map's tiles come from OpenStreetMap, as on the dashboard.

"Table" opens a page with all of them: when, where, what you saw, the score
the server gave at that time, and your note. Click a report's time for its
detail: the place and its coordinates, the clouds you saw, your note, and the sky the server has
for it (score, cloud toward the aurora, Kp, moonlight, and whether it was
logged that night or looked up later). "Edit" there changes what
you saw, the sky and the note, and for a report from "Somewhere else" the time
and the place too, by the same rules as a new report: with another hour or
place it waits for its sky again. The other reports are tied to what the server
logged at that time and place. "Delete" removes a report and its photo for good.

(a-photo-of-the-night)=
If the server's host keeps photos (`PHOTO_DIR`), a report can have one photo of
that night. Add it on the report form, or in the report's detail: "Add a photo", then "Replace the photo" or
"Remove the photo". Your browser shrinks it before sending (2400 pixels on the
long side, a JPEG of at most 3 MB), and the server draws it again before
keeping it, which drops what the camera wrote into the file, such as where
and when it was taken. Only you can see it, when signed in; the server's host
can read the files on the server's disk.

To show a photo to everyone, tick "Show this photo to everyone" under
it, on the report form or in the report's detail. It then appears on the dashboard's map and in the gallery with the date and time, what you
saw and the Kp of that night, at a place blurred to about 50 km: never your address,
your place's name or your note. Untick the box to take it back; a photo you
replace is private again. By ticking the box you agree to the photo rules:

- your own photo of the sky that night;
- no faces and no personal details;
- nothing offensive.

The host can take a photo down, and closes the account of anyone who breaks
these rules: no more alerts and no way to sign in. On the page, the line under
the box says that ticking it agrees to the rules, and "rules" opens the same list.

On the dashboard, shared photos are soft patches on the map, one per area,
with the number of photos there; zoomed out, areas close together share one patch
with their sum. Click a patch to see them. The list beside
"Photos" chooses how far back: the last 24 hours (the default), week, month,
year, or all time. "Gallery" at the top opens the gallery (`/gallery`): all of
them, newest first, up to 500. "Show on map" under a photo opens the map at its
patch, which is only as exact as the blurred place.

Your alerts and your sign-in use the same address. To change it, open
"Account and channels", press "Change address" and enter the
new one. A
link is mailed to the new address and works for 24 hours; open it and press
the button on the page. Until then your alerts keep going to the old address.
Afterwards sign-in codes go to the new address, browsers that were signed in
from the old one are signed out, and the old address gets a notice with a link
that undoes the change. That link works for 7
days, and the address cannot be changed a second time until they are over or
the change is undone.

Anyone who can read your mail can sign in as you and change your alerts,
including the address they go to, so do not pass a code on. If your alerts
were moved to an address that is not yours, use the undo link in the notice;
after 7 days, ask the host to move them back. "Sign out everywhere else" on
the page signs out every other browser: use it when a phone or computer that
was signed in is lost.
"Sign out" forgets you on that browser only; a new code signs you back in. A
code is mailed at most once a minute and ten times a day (twenty from different
internet connections), and only to an
address that is already an email subscriber here, with its alerts on or off.
Five wrong tries end a code; ask for another.

SMS and inReach subscribers cannot sign in yet: their alerts are changed by the
host.

## How often you hear from it

- **One alert per subscription per `ALERT_COOLDOWN_HOURS`** (default 6).
- **One alert per recipient per `RECIPIENT_ALERT_GAP_HOURS`** (default 6),
  across all of that person's subscriptions. When several places qualify in the
  same cycle, only the best-scoring one is sent.
- **Only when it is dark** at the place, and only on the current conditions:
  OpenNight is a nowcast, so the lead time is short. Look when the alert arrives.

A failed send still starts the cooldown, so a broken channel is not retried
every cycle. If `NTFY_URL` is set, each failure posts a one-line notice there,
and the [admin page](admin.md) lists it with its reason.
The cooldown is saved before the alert goes out. If the server stops between
the two, or fails while it writes the message, that alert is lost rather than
sent twice.

## Worth the drive

Cloud often breaks an hour up the road. Add `"max_drive_minutes": 120` (up to
240) to a subscription and each of its locations becomes a home point: every
cycle the server also scores sites on a ~25 km grid within that drive, and when
one is worth it, alerts on that site instead of home:

```text
OpenNight aurora: Logan UT 41.924,-111.810 (1h20) 62%. SLC 15%. Kp 6.3, 01:10-01:40 MST. Saw it? Reply Y or N
```

That is the site (the nearest town, or e.g. `85km NNE` if it has no name), the
coordinates of the road beside it, the drive time, the chance there, then the
chance at home.

- A farther site has to score higher. Its worth is its score minus
  `REACH_PENALTY_PER_HOUR` (default 10) points per hour of driving; it is
  picked only when that worth clears your threshold **and** beats the home
  score. The best worth wins.
- Drive time is by road, from the [OSRM](https://project-osrm.org/) server in
  `OSRM_URL`, which is sent your location's coordinates and the sites' once
  each time the server starts. A site
  more than 2 km from a drivable road, with no route, or farther by road than
  your limit is never suggested, and the coordinates in the alert are the
  nearest point on the road. The grid is still laid out by a straight-line
  estimate (distance × 1.4 at 80 km/h), so a site that is closer by road than
  that estimate can be missed.
- If that server does not answer, or `OSRM_URL` is blank, the estimate is used
  and every grid point counts, lakes and roadless ridges included.
- Roads say nothing about land access, closures or the kind of road: check the
  coordinates before you drive. The score is for the grid point, up to 2 km
  from the road point you are sent to, where terrain may hide more of the
  horizon.
- It is still one alert per recipient per `RECIPIENT_ALERT_GAP_HOURS`.
- Weather for the sites is fetched only at night, only for sites the aurora
  forecast could make worth it, and at most 50 per subscription.

## When someone nearby sees it

"Seen within" on the [member page](#changing-your-alerts) also alerts you when
another subscriber sees the aurora within that distance (50 to 500 km), even when
your score is below your threshold:

```text
OpenNight aurora alert, SLC: seen about 100 km away in the last hour, score 18/100. Kp 6.3, cloud 10%. 01:10-01:40 MST. Saw it? Reply Y or N
```

It is off until you set a distance. The aurora is 100 km up or more, so people
hundreds of km apart can see the same one.

- What counts is a Y reply to an alert that is under an hour old at the next check,
  or a report on the member page of a time in the last hour. One person's word is
  enough, so it can be wrong.
- It goes out with the next check (every `CHECK_INTERVAL_MINUTES`), only while the sun
  is at least 9° below the horizon at your place and the sky towards the aurora is less than 80% clouded.
- The limits on [how often you hear](#how-often-you-hear-from-it) count it like
  any alert, so nobody who was just alerted hears again.
- If your own reply or report is one of those, you are not told that someone
  else saw it.
- The alert never says who saw it or where, and the distance is measured to the
  middle of a square of about 50 km around them. If you set a distance of 50 km, a
  sighting that near can be missed.
- Someone who gets alerts at two addresses can be alerted by their own reply: the
  server cannot tell that both are the same person.
- Your answer is kept, but the [calibration](calibration.md) does not learn from it.

## Replying

Reply **Y** if you saw the aurora, **N** if you looked and did not. Any channel
works: an SMS reply, an email reply, or a message from the inReach. A
notification has the two answers as buttons, "Saw it" and "Looked, didn't see
it", where the phone shows buttons; a tap on it opens a page with both and
"Didn't look", which stores nothing, because someone who did not look says
nothing about the sky. Opening the site clears its notifications, and the
buttons with them; a report on your page answers the same. An email reply counts
only from the address the alert went to, and only when the host's mail provider
[confirms that address](channels.md#email). Each reply
is stored as an observation and linked to the conditions of the alert it
answers; this is the data the model is fitted on, and "N" replies matter as
much as "Y". A quick Y can also
[alert members nearby](#when-someone-nearby-sees-it), without saying who or where
you are. A night without an alert can be reported on the
[member page](#changing-your-alerts), or logged in a spreadsheet
([Collecting observations](collecting-observations.md)).

## Stopping

SMS subscribers can text **STOP** (or STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT,
REVOKE, OPTOUT)
to pause all their subscriptions, **START** to resume them, and **HELP** for a
one-line description. Every alert email from a server with the member page on
has a "Stop these emails" link: it opens a page with one button, which turns all your
places off without signing in. The "unsubscribe" button of your mail program
does the same. To turn alerts on again, sign in on the
[member page](#changing-your-alerts), where you can also turn off one place
only. After a change of address the links in older emails do nothing. The host can turn any subscription off with
[`DELETE /unsubscribe/…`](http-api.md#unsubscribe). Subscriptions are
deactivated, never deleted, so their history stays with the calibration data.
