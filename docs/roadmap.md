# Roadmap & known issues

What is still to do, ordered by impact within each section. New findings go
here first. When an item lands, move it to [Done](#done) as one line with its
PR; the commit and the code hold the detail.

Legend: `[ ]` to do · `[~]` partly built

---

## Headline features

- [~] **Calibration.** The loop is wired end to end (capture, fit, load,
  calibrated score; see [Calibration](calibration.md)). It needs **real labels**
  to improve on the hand weights.
  - [ ] Backfilled rows take `ovation_prob` from an archived-Kp oval model, not
    from OVATION, so a fit on live and backfilled rows together has some skew.
    That model (`kp_oval.py`, also used by tonight's outlook) has only an
    equatorward edge, so inside the polar cap (poleward of the oval) it
    approaches 100 % rather than rolling off like live OVATION.
    One model for both (OvationPyme) would remove it, but its `aacgmv2`
    C extension did not install on Python 3.14.
  - [ ] A reply sent after a *later* alert at another place is attributed to the
    later one: replies carry no reference to an alert. The same goes for one
    written up to 5 minutes before the later alert and read after it.
  - [ ] Only the time of the newest send attempt is kept. A reply that may be
    about a failed alert is linked to nothing, but when another attempt has
    followed before the reply is read, it is linked to the alert before the
    failed one.
  - [ ] Live rows logged before #33 hold overhead total cloud and the raw moon
    phase, and rows from before 2026-12-09 a constant 20 mm of water vapour.
    Leave them out of a fit if they ever get labels.
  - [ ] Rows logged before #82 hold the moon's lit fraction on the wrong scale
    (up to 0.13 too bright for a waning moon), and a CSV row imported before
    it may be from daylight.
  - [ ] Decide with labels whether Kp earns its place: compare the
    cross-validated Brier score with and without `--drop kp`.
  - [ ] The cloud layers' optical depths (10 / 4 / 0.4) are climatological
    guesses: candidates for fitting.
- [~] **Viewing geometry.** Built ([the model](scoring-model.md#viewing-geometry)).
  Refinements left:
  - [ ] van Rhijn limb brightening, which partly offsets extinction for a thin
    layer.
  - [ ] 630 nm red aurora at 200–400 km is visible farther and extinguished less
    than the green line assumed here.
  - [ ] AACGM coordinates instead of the centred dipole.
  - [ ] Terrain horizon and the 60 km cloud sample are fetched poleward only;
    when the aurora lies toward the equator, the horizon is taken as flat 0°
    and overhead cloud stands in.
- [~] **Reach: "worth the drive" alerts.** Built ([how it works](alerts.md#worth-the-drive)),
  not yet run against live Open-Meteo.
  - [ ] **Live check.** First cycle of a new 3 h subscription: about 150 sites, 8
    elevation requests, 2 road requests, then cloud and AOD for at most 50 sites. Confirm the
    alert and tune `reach.WEATHER_SITES`.
  - [ ] **Sites know roads, nothing else**: no private land, military ranges
    or closures, and an unnamed track counts as a road. The road data is from a
    public demo server with no uptime promise, held in memory, so it is asked
    for again after every restart. Options: a curated site list, a land
    ownership layer, storing the road data.
  - [ ] The grid is sized by the straight-line estimate, so a site closer by
    road than distance × 1.4 at 80 km/h is never considered.
  - [ ] Only the alerted site's snapshot is logged, so nothing records that a
    site *would have* alerted, and a `/report` never links to a site. Log the
    best site each cycle if the calibration needs it.
  - [ ] The clear-sky pre-screen is a strict upper bound only for the weighted
    product. A fitted calibration with a negative cloud, AOD or PWV coefficient
    could skip a site.
  - [ ] Reverse-geocoded names are the containing town or county, which may be
    some km from the node; the coordinates are the truth.
  - [ ] Not handled: the antimeridian and latitudes beyond 85°.
- [~] **Forecast for tonight.** Alerts are a nowcast: they fire only in current
  darkness, so the lead time is short. The dashboard has an hourly outlook.
  - [ ] Nothing verifies the outlook. Kp forecasts are good to about one unit
    and 3 hours, and the oval model has no local-time structure. Log outlook
    against the later nowcast before any "tonight" *alert* is built on it.

## Comets

The page and its model: [Comets](comets.md).

- [ ] **Observed brightness.** The magnitude is JPL's forecast, which was much
  too faint for C/2023 A3 at its best. Observers' reports
  (COBS, the Comet Observation Database) would fix that; its licence has to be
  read first.
- [ ] **Browser check.** The page was written without a browser: the drawings,
  the phone layout and a screen reader are untried.
- [ ] **The coma's magnitude is assumed.** A comet is asked to be one magnitude
  brighter than a star to show by eye; nothing was measured.
- [ ] **Alerts** when a comet becomes visible by eye from a subscriber's place.
- [ ] The comet on the [sky chart](sky-chart.md), and photos of it in the gallery.
- [ ] Left out of the model: the glow toward the set sun, forward scattering,
  the tail, terrain, planets' pull on the orbit.

## Meteor showers

The page and its model: [Meteor showers](meteors.md).

- [ ] **Alerts** for a shower's peak night at a subscriber's place. The alert
  text says "aurora" today and the threshold is an aurora score, so this needs
  its own text and its own setting.
- [ ] **Browser check.** The chart and the list were looked at in Firefox, at the
  width of a computer and of a phone. A real phone and a screen reader are untried.
- [ ] **No check against counts.** The rates were never compared with what
  observers reported for a place and night (the IMO's visual database has
  such counts).
- [ ] **City skies and twilight.** The limiting-magnitude formula is
  extrapolated below 18 mag/arcsec², and gives a milder loss than Bortle's own
  magnitudes. Twilight alone is brighter than that from the sun 10° down. The
  sky chart shows the same limit.
- [ ] **Shower table is the 2026 working list.** The IMO revises it each year;
  nothing reminds anyone to update `SHOWERS`. Outbursts the calendar
  predicts for single years are not in it.
- [ ] **Leonid and Lyrid activity slopes** are not from Jenniskens's table.
- [ ] Left out of the model: sporadic meteors, radiant drift, zenith
  attraction, haze, terrain, twilight at low elevation (the fit is from a
  2600 m site, where twilight is about 30% fainter; the sky chart uses it too).

## The night sky

- [~] **Sky chart.** A first draft is built ([what it shows](sky-chart.md)).
  - [ ] The constellation figures are this project's own, for 56 of the 88
    constellations, and were checked by eye on four charts only.
  - [ ] With the sun less than 5° below the horizon the twilight fit is used
    beyond its measurements, and with the sun up the faintest star the API
    returns means nothing.
  - [ ] The chart and the meteor page work out the height of the sun and the
    moon with different code, so their faintest star differs by up to about
    0.8 magnitudes in the minutes around moonrise and moonset, and by about
    0.3 around sunrise and sunset.
  - [ ] One limiting magnitude for the whole sky: no extinction toward the
    horizon, no glare near the moon, no haze, and the forecast cloud is a
    number beside the chart, not drawn on it.
  - [ ] No refraction, and Saturn's rings are left out of its brightness.
  - [ ] The date is not in the page's address, and the page starts empty for a
    visitor without a place.
  - [ ] A name that has no room on the chart is left out, on a phone sometimes
    a well-known one such as Orion.

## Channels

- [ ] **Unknowns in Garmin's reply flow** (from two live messages, Nov 2026):
  whether an old token keeps resolving once newer messages exist (treated as
  "expired", stored ids are used); what the page answers for an expired token (an
  HTTP 5xx or 429 is taken for an outage, so a token that always gets one is
  tried at every poll until its mail is a week old); whether the POST needs the
  page's cookies (a send from cached ids may have none); whether legacy
  (non-Messenger) pages have a stable id (they are keyed `legacy:<Guid>`, which
  may be per message, so a legacy device may need pairing again after each
  message).
- [ ] The conversation's newest inReach message is the one processed last, not
  the one sent last. A mail held up by a Garmin outage can take that place, and
  the next alert then replies to an older message.
- [ ] Email replies have not been exercised against a real mailbox. A reply whose
  sender the mail provider did not confirm is dropped, and its writer is not
  told; that includes everyone whose domain has no DMARC record. The provider's
  header was only seen in Fastmail's form, and nothing checks that the provider
  writes one.
- [ ] **Notifications from the site were tried on one Android phone only**,
  with Chrome: a test and an alert arrived, and the phone said it showed the
  alert. Its two buttons were not pressed, and whether the dot on the app's
  icon goes when the site closes its notifications was not seen. Not known:
  whether an iPhone shows the two answer buttons (a tap opens the page with
  them either way), and whether the other push services take this server's
  signature and `VAPID_SUBJECT`.
- [ ] Opening the site closes an alert's notification with its two buttons,
  and so does unlocking a phone that has the site in front: a page cannot
  tell the two apart. The alert is then answered by a report on the member
  page or a reply to its email. The page could ask the question itself when
  it closes such a notification.
- [ ] A place with its email off is told only by notification, and a push
  service that took one does not say whether the phone ever showed it: such an
  alert is not mailed later. A notification that failed is not tried again.
- [ ] A device that its push service refuses for another reason than "gone"
  (after a new key pair, say) is tried at every alert until the member
  removes it. "Sign out everywhere else" leaves the other devices'
  notifications on. The place's name is in the notification, so it shows on
  a locked screen.
- [ ] A notification's key is stored once the server has sent to every
  device of the member. A phone that reports "shown", or answers, while a
  slow push service still holds up another device of the same member is not
  counted. The limit on answers is one for the whole server (30 a minute), so
  one client can use up a few minutes of it, and several can use up the day.
- [ ] An alert leaves out a place name in another script (Cyrillic, Greek)
  whole: its text is ASCII, and only Latin letters are spelled in it.

## Web service (opennight.app)

Design and the owner's open decisions: [service-design.md](service-design.md).

- [ ] **Browser check** of every page since the map fills the window: phone
  layout, the sliders and the share box, and the console for anything the
  Content-Security-Policy blocks.
- [~] **Phase 1: go public read-only.** opennight.app is public through a
  Cloudflare Tunnel with a path allowlist. Left: an edge cache rule for
  `/api/public/*`.
- [ ] **Phase 2: admin actions** (deactivate subscriptions, reload calibration;
  adding a person, pairing an inReach and a test message to it are done)
  with the admin's member sign-in and an audit log. The admin page shows
  what became of each alert, failed sends with their reason.
- [~] **Member page.** An email subscriber signs in by a mailed code, changes
  or pauses their own places, moves their alerts to another address and
  reports what they saw ([how it works](service-design.md#member-sign-in)).
  Left:
  - [ ] Signing in by a mailed code has not been tried in a browser or a mail
    client. The "Change address" form and the confirm and undo links of an email
    change have not been opened in either. A mail client that drops the part
    after `#` would land on the sign-in form. The dashboard's "My sky" link has
    not been seen on a phone, and the "My observations" form has not been
    opened in a browser.
  - [ ] The page of all observations gets the newest 1000 and is not paged.
    It and the map on the member page have not been opened in a browser.
  - [ ] A report takes one photo, from the report form or its detail on the
    table page. Shrinking and sending it have not run in
    a browser. A photo is no input to the fit.
  - [ ] Shared photos show at once, with no approval, and the host takes one
    down from the command line (`opennight photos`), not from the admin page.
    Sharing is ticked for each photo; there is no "share all mine".
  - [ ] A photo file that could not be deleted when it was replaced, or when
    its upload failed, stays on the drive, not public, until someone removes
    it by the name in the log.
  - [ ] An account closed for breaking the photo rules (`opennight photos bar`)
    is not told: its link stops working and no new one arrives. Closing
    deletes nothing, the photo's files included.
  - [ ] A shared photo is dated in the time zone of its blurred place, which near a
    zone line or a coast can be an hour off.
  - [ ] A report put on what was logged, at one of a member's places or at an alert's
    site, cannot get another time or place: delete it and report again.
  - [ ] A deleted or moved report leaves the conditions that were looked up for it
    in the database, without a place. Its number can go to the next new report, so a
    page left open from before would change that one.
  - [ ] Importing a CSV file again brings back a report from it that was moved or deleted.
  - [ ] A member can label every logged check of a night, and a reply and a
    report one check apart land on two snapshots. The fit counts each as
    an independent label. Only daylight is refused: a report in twilight is
    kept, and the fit has no feature for how dark it was.
  - [ ] A report on the member page after an alert for a sighting nearby can land on
    the next check's snapshot, which the fit does learn from, unlike the alert's own.
  - [ ] A report or reply about a "worth the drive" alert counts with the sky
    logged at the site when the alert was sent, which can be hours before
    the person got there.
  - [ ] A report "somewhere else" counts only once the daily look-up has
    found its night in the archives, some days later. The look-up takes 100
    reports a day, oldest first, so 100 that never link (daylight ones from
    `POST /report`) would hold up the rest. Its aurora
    strength is the Kp oval model, not OVATION, and its haze is a typical
    value when the aerosol archive does not answer or does not reach back
    that far (August 2022 for its global data). An old night, from 1940 on, is
    paired with today's light pollution and today's geomagnetic pole. The same place given two ways
    (a name, then coordinates) is two labels, and so is a report "somewhere
    else" for a place that also has an alert.
  - [ ] A report links to the nearest snapshot within 3 hours. Where the place
    was not checked for a while (alerts off, the server down), that is the sky
    of up to 3 hours earlier or later, and the daylight check looks at the
    report's time, not the snapshot's.
  - [ ] A place a member removed is kept (switched off and hidden), and
    places removed and never added again are not counted or cleaned up.
  - [ ] An invite never ends. The address stays a member with no place: the
    admin page does not list it and nothing removes it, anyone who types it
    at `/account` has a code mailed to it (up to twenty a day), and no other
    member can move their alerts to it.
  - [ ] A stop link from before a change of address does nothing, but its page
    still says the alerts are off: the answer must not tell whether a token is
    real.
  - [ ] SMS and inReach recipients have no way to be sent a code.
  - [ ] The limits on sign-in codes and confirm links (per address, per
    member, and 100 a day for the server) are in memory and reset on restart.
  - [ ] Someone who knows a member's address and has several internet addresses
    can keep them from signing in: five wrong tries end a code, and twenty
    requests use up the address's codes for a day. One visitor alone can send
    for ten of them and try 20 codes a day. Browsers already signed in are not
    affected.
  - [ ] The sign-in page tells whether an address gets alerts here, up to 50
    times a day for the whole server and 10 for one visitor. The count is in
    memory.
  - [ ] There is no list of the browsers a member is signed in on. A lost one
    that is still in use stays signed in until "Sign out everywhere else".
  - [ ] The cap on member mails is one for the whole server, so a signed-in
    member who fills it can tell from what is still mailed whether an address
    gets alerts here.
  - [ ] The page does not show an email change that is waiting, and the only
    way to cancel one is "Sign out everywhere else". After a change the address cannot be
    changed again for 7 days unless it is undone, and the page does not say so
    until it is tried.
  - [ ] The undo link of an email change is mailed once. If that mail fails or
    is deleted, nothing sends it again and the way back is the host.
  - [ ] The member page's mails have the aurora mailbox as `Reply-To`, like an
    alert, so a subscriber's reply to one that starts with yes or no is read as
    a sighting label.
- [ ] **Phase 3: public email sign-up**: double opt-in, caps, privacy page.
  Needs a sending domain with SPF/DKIM.
- [~] **Count the daily Open-Meteo allowance.** The calls of the last
  24 hours are counted, and the public searches stop at 7,000, or at 3,500 in an
  hour. The count starts again at a restart, look-ups in the archives (old
  reports, `opennight import`) are not in it, and the alerts and the map have no
  stop of their own. Left: show it on the admin page, before raising the
  subscription count. If it gets
  tight, raise `openmeteo.FORECAST_TTL_S`.
- [ ] **Nearby search budget.** About 150 Open-Meteo calls per uncached search,
  capped at 30 searches a day for the whole server, or fewer when its weather
  allowance runs low (repeating one of the last ten areas within 50 minutes is
  free). A popular site needs a paid Open-Meteo plan,
  a coarser lattice, or a shared tile cache.
- [ ] **Viewpoint limits.** "Best spots" sees only the three rasters: no lakes,
  roads, land ownership or closures. A dark flat lake wins (it puts spots on the
  Great Salt Lake), and it favours summits. Needs a land/water mask and a
  road-distance layer, or a curated site list. Its drive times are still
  straight-line estimates; reach alerts check roads (`roads.py`).
- [ ] **Light pollution is modelled from a picture.** The raster spreads NASA's
  2016 night-lights image by Walker's distance law
  ([Light pollution](scoring-model.md#light-pollution)). The image is not
  calibrated radiance, the constants are hand-set, terrain does not shade the
  glow, and it is zenith brightness, not the sky toward the pole. Small towns
  and high-latitude towns read about a class too dark. Better inputs: the
  Falchi et al. 2016 sky-brightness atlas (CC BY-NC, 2.9 GB, by request from
  GFZ) or calibrated VIIRS radiance.
- [ ] **Horizon raster limits.** ~1 km tile pixels smooth narrow ridges (angles
  read low), and a cell median hides the valley-floor/summit difference.
- [ ] **Map approximations** (`grid.py` docstring): flat horizon,
  median-of-five Bortle, haze interpolated from points 2.5° × 5° apart, and the
  aurora in view, darkness and moonlight interpolated between cells of 1°.
- [ ] **Map tiles** come from OpenStreetMap's public servers (light use only),
  darkened with a CSS filter. Pick a provider with fitting
  terms before the site is public.
- [ ] **Place search rewrites `geocode_cache.pkl`** on every new name (bounded by
  the 500/day budget). Move the geocode cache to SQLite before public sign-up.
- [ ] **Dashboard colour ramps were chosen by hand**; not run through a
  colour-vision check.

## Self-hosting

- [ ] Instance settings from the design doc (`INSTANCE_NAME`, a contact address
  on the page).
- [ ] No published image: self-hosters build locally.
- [ ] No version tags or changelog: a self-hoster tracks `main`. Tag releases
  (and publish the image) once others run it.

## Risks

- **A slow disk can still fail an alert check's write.** A commit on a busy SD
  card holds SQLite's write lock. Requests wait 30 s for it, but the check cycle
  and the Twilio webhook give up after 5 s, because they run on the event loop.
- **The inReach channel scrapes an undocumented legacy page.** Garmin's emails
  link to `inreachlink.com` → `messenger.garmin.com` (a Next.js app we can't
  script); we use the legacy `explore.garmin.com/textmessage/txtmsg` page for the
  same token and its JSON endpoints (`NonExploreUserTxtMsg` / `TxtMsg`). **If
  Garmin retires that page, or changes its hidden inputs or `replyCommon.init`,
  the channel breaks.** A page without the expected pieces raises "page format
  changed"; anything but HTTP 200 + `"Success": true` is a failure; `NTFY_URL`
  gets a notice; the cooldown stops repeat attempts. Test with a real device
  before each trip.
- **While NOAA is down or one of its feeds has stopped updating, no alert goes
  out and no snapshot is logged.** A check needs both OVATION and Kp. Since
  #82 a feed that downloads but is older than its limit (OVATION's grid 60 min
  past the time it is for, Kp's newest value 30 min old) counts too. After
  three checks in a row that scored no place, `NTFY_URL` gets one notice;
  without it only the server's log says so. The count does not survive a
  restart, and a server where some places score and others do not is not
  noticed.

---

## Done

- Calibration loop: labels, fit, metrics, calibrated score, backfill importer,
  archived-Kp oval model.
- Viewing geometry: poleward sampling, geomagnetic bearing, low-elevation
  extinction, terrain gate. An `.env` that sets `WEIGHT_HORIZ=0.5` still counts
  the horizon twice: remove the line.
- Model: P(present) × P(visible | present); Kp flagged as repeating OVATION; moon
  altitude; layered cloud on the sight line; real water vapour.
- Reach alerts; per-recipient send cap; STOP/START/HELP; one-segment alert text.
- Reach alerts use drive times by road and skip sites with no road nearby (#37).
- Alerts when another subscriber sees the aurora within a distance each member sets
  (#105).
- Channels: SMS, email, Garmin inReach; collect-only without credentials.
- Dashboard, admin page, `/api/public/*`; elevation and horizon rasters; best
  spots; tonight's outlook.
- The admin page opens with the owner's own member sign-in, `ADMIN_EMAIL` (#49).
- Member page: sign-in by a mailed code that lasts 15 minutes; the token is no
  longer mailed, and the upgrade signs every member out once (#52).
- Sign-in page: it says when no alerts go to the address typed, and the form
  is one card (#53).
- Admin page: an "Add a person" form (an email address and a place), with
  the admin's own sign-in (#54).
- Member page: add and remove places. "Add a person" takes an address only
  and mails an invite (#56).
- Shared Open-Meteo limiter and batched forecast cache for the checks (#1), then
  for reach, nearby and the map (#34).
- Self-hosting kit, Raspberry Pi guide, documentation site (#7), CI and typed
  models (#2, #5).
- Late check runs, NOAA blips and the reach pre-screen no longer lose alerts
  (#32).
- Logged features match the scored ones, one label per alert, 15-minute mean Kp,
  signed Twilio webhook by default, smaller public budgets (#33).
- The map scores cloud by layer, like a point check (#34).
- Member page: sign-in by a mailed link, the `Recipient` table, changing and
  pausing your own places (#36).
- Member page: changing your own email address, confirmed from the new one and
  undone from the old one for 7 days (#39).
- Member page: "My observations", reporting a night at one of your places,
  at a site an alert sent you to or anywhere else, with a daily look-up of
  the sky for reports elsewhere; one label per recipient and snapshot (#43).
- Member page: my observations on a map, colored by what I saw or by how
  recent, and all of them in a table with each report's sky (#46).
- Member page: a report says whether the sky was clear, partly cloudy or cloudy,
  to check the cloud data against (#99). The fit does not use it yet.
- Admin page: a calibration section, with the labels so far and the weights a
  fit to them gives (#87).
- `opennight calibrate` writes a file only with ten labels of each kind; the
  moon's lit fraction on astral's scale; a NOAA feed that stopped updating is a
  failed refresh; one retry a minute after a failed refresh (#82).
- Meteor shower page at `/meteors`: the expected meteors an hour at a place,
  tonight and at each shower's peak, from the ZHR, the radiant's height, the
  sky's brightness and cloud (#97).
- Hourly cloud on the map from a 10 km weather model, NOAA's 27-day Kp outlook, and a
  place kept from page to page (#104).
- The map scored at 28 km, every node of NOAA's GFS file, in one call on arrays (#109).
- A report's time is read, and shown, in the time zone of the place (#111), and so are the dates of shared photos (#112).
- A member can correct a report (#113), and move or delete it (#114).
- A request body is limited to 64 kB, and the map answer, a sky chart, a NOAA download and a map overlay are each made once for all who ask together (#135).
- An alert is not sent again when its record cannot be saved, and one failed write no longer ends the check for everyone after it (#136).
- Kp no lower than the last finished 3-hour block's, live and reconstructed, and light pollution read between the centres of the cells around a place instead of from a neighbouring cell (#137).
- A new report no longer takes over, or deletes, the photo of the report it would replace (#138).
- REVOKE and OPTOUT stop SMS alerts; a member who reported the aurora is not alerted that someone else saw it; an alert spells ø, þ, ł and the like instead of dropping them; an email reply in HTML with a style block, or in a charset Python cannot read, is read, and HTML mail is read in one pass (#140).
- The map goes on updating when its haze refresh fails, with a haze forecast up to a day old; "Best spots" says when it was scored and leaves the map after half an hour, and the meteor page dates its night and loads again after an hour (#141).
- Live scoring also looks toward the equator, so places poleward of the oval still see it (#100).
- The meteor page and the sky chart take the faintest star from one model, with the measured twilight on the sky chart too (#142).
- A report is no longer stored, or moved, for an address that changed while its place was looked up; an id too large for the database is refused; the answer to a report leaves a form opened after it alone; and `opennight import` reads its template saved again by a spreadsheet program (a byte-order mark, the legend line in quotes), keeps a row whose note holds the word "example", and names a row with a number it cannot read instead of stopping (#143).
- Comets page at `/comets`: when, where and with what a bright comet can be seen from a place, from JPL's orbits; its link shows only while one is expected to be brighter than magnitude 7, and always for the admin (#145).
- `GET /api/member/me` no longer carries the member's last reports, which no page read and every page of a signed-in member asked for; `GET /api/member/observations` has them (#146).
- A place can be a plus code from Google Maps, full or short with its town, and the answer to a street the map lacks says what to paste (#147).
- The map page says to look toward the equator when the best aurora is on that side, tells the time of a check at the place, and draws the elevation and terrain layers half a cell further west, where their cells are; a new report is answered with no body (#148).
- Every alert email has a link, and the headers for a mail program's own button, that stop the emails without signing in (#149).
- The map is no longer blank after a restart: the server keeps the map it had when it stopped and shows it until the first build is done (#150).
- The night chart of the meteor page has a named row and a scale of its own for the rate, the heights and the cloud cover, and the year's showers are one list on one scale (#151).
- Names on the sky chart no longer cover each other and keep a readable size on a phone, and the text beside it is a short list and tables (#152).
- A reply to an alert still counts after its member paused or stopped the alerts, a reply that changes a report corrects its shared photo at once, an archived Kp is only that of its own 3-hour block, hours without a connection no longer use up the day's public searches, and the map's layers are drawn at the middle of each row of pixels (#155).
- A checked point's card links to the nearest live sky cameras where it is night (#158).
- The aurora page shows the solar wind of the last 6 hours and NOAA's geomagnetic storm watch; neither is in the score (#157).
- The map has one Aurora layer, the oval as a glow with a switch that adds where it is in view from (in cells of 0.25°), and new colours: the score from dark purple to yellow, darkness from light to dark, and green only for the aurora (#159).
- The admin page pairs a waiting inReach with a place and sends it a test message, with the admin's sign-in (#160).
- A "?" beside Kp and the solar wind explains them, the aurora's power is shown for both hemispheres, and its chart keeps the hours before 00 UTC (#162).
- The Kp chart has a title, and the hours to come of NOAA's current day count as a forecast on it and in the storm watch line (#164).
- Pillow 13 and Starlette 1.11, ahead of the full lock upgrade; the body limit leaves GET requests alone (#180).
- Each alert keeps what became of its send (sent, collect-only or failed, with the reason) and the admin page lists it; `NTFY_URL` hears of three checks in a row that scored no place; a placeholder for `TWILIO_FROM_NUMBER` no longer counts as configured (#181).
- A member can turn on notifications from the site for each phone or browser: an alert for their place shows there with "Saw it" and "Looked, didn't see it" buttons, and the admin page says whether the phone showed it. Not tried on a phone yet (#182).
- A search that does not find a street address lists the US addresses like it, from the US Census Bureau, to pick from (#163).
- The meteor page and "best spots" let other requests in while they calculate (#183).
- The browser tab shows the main logo on all of the site's pages (#184).
- One visitor gets only a part of each day's search budgets, and of a member's sign-in codes and tries (#185).
- The event loop test measures three places, so one pause of the machine does not fail it (#186).
- The server's log leaves out the places, addresses and tokens it used to hold (#188).
- Opening the site clears its notifications, and the thanks for an answer goes by itself (#189).
- The lowest threshold a member can set is 1; only the host's own sign-in can set less (#190).
- Each place on the member page has a button for each channel, Email and App, one pop-up sets a device up, and changes are saved as they are made (#192).
- An email reply counts only when the mail provider confirmed its sender (#191).
- A place can have a nickname, a spot on the member's map can be named as a place without alerts, and a report can be made at a place with its alerts off (#193).
- New places on the comets page are worked out one at a time, so the server keeps answering others (#194).
- The report form can fill in where the device is now (#195).
- The private JSON API is off until the host sets a password, and the Docker image holds nothing of a host's `data/` (#197).
- "Change address" is with the account on My sky, and the Email channel says where it is (#196).
- My sky is three cards: places, observations with "Report a night", and the account with its channels (#198).
- Each browser has a sign-in of its own, which ends after 90 days without a visit; the database keeps only its hash (#200).
