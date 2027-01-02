"""
The check cycle: score every subscription, decide who is alerted, send, log.

The scheduler (``main.py``) runs ``check_all_subscriptions`` every
CHECK_INTERVAL_MINUTES.  An alert goes out when a subscription's score meets its
threshold AND its cooldown has elapsed, through its channel
(``channels.deliver``: Twilio SMS, email or Garmin inReach).  An email member
who turned notifications on gets it as the email, then on their phones
(``channels/push.py``), or for a place with its email off on the phones alone.
A recipient with
several subscriptions gets at most one alert per RECIPIENT_ALERT_GAP_HOURS, for
the best-scoring location.  A subscription with ``max_drive_minutes`` also
scores nearby sites and alerts on one that is worth the drive (``reach.py``).
A subscription with ``sighting_km`` is also alerted when someone else reports
seeing the aurora within that distance, whatever its own score.

Elevation and horizon are fetched once on the first check and cached in the
database row so subsequent checks only hit the dynamic-data APIs (OVATION, Kp,
weather, AOD).  The Bortle class is read from the local raster every check.
"""

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, replace

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from opennight import channels, lattice, messages, photos, reach
from opennight.checker import AuroraChecker, CheckResult
from opennight.config import settings
from opennight.db import (
    AlertLog,
    Observation,
    PushDevice,
    Recipient,
    Subscription,
    get_db,
    new_token,
    utcnow,
)

log = logging.getLogger(__name__)

checker = AuroraChecker()

# How long after someone saw the aurora others nearby are still told.
_SIGHTING_AGE = dt.timedelta(hours=1)
# What subscribers said themselves: not the JSON API, which can be open, nor an import.
_REPLIES = ("email_reply", "sms_reply", "inreach_reply", "push_reply")
_SIGHTING_SOURCES = (*_REPLIES, "member_page")
# The darkness from which it is worth sending someone out: the sun 9 degrees down.
_DARK = 0.5
# From this much cloud on the sight line, percent, a sighting elsewhere is no use.
_OVERCAST = 80.0
# After this many checks in a row that scored no place at all (NOAA down, say),
# the host is told once, and once more when a check scores again.
_UNSCORED_CHECKS = 3
# Kept in memory: a restart starts the count again.
_unscored = 0
# As much of a failed send's reason as a snapshot keeps.
_ERROR_CHARS = 200


@dataclass
class _Scored:
    """
    One subscription's result for the cycle.

    *pick* is a reach site that is worth the drive (reach.py), in which case the
    alert is about that site.  *seen_km* is how far away someone else saw the
    aurora, set only when nothing else qualifies.
    """

    sub: Subscription
    result: CheckResult
    pick: reach.ReachPick | None = None
    seen_km: float | None = None

    @property
    def qualifies(self) -> bool:
        # A pick already meets the threshold after its drive penalty.
        return (
            self.pick is not None
            or self.seen_km is not None
            or self.result.score.visibility_score >= self.sub.threshold
        )

    @property
    def worth(self) -> float:
        """What ranks a recipient's candidates: the score, less any drive penalty."""
        return (
            self.pick.worth
            if self.pick is not None
            else self.result.score.visibility_score
        )


async def check_all_subscriptions() -> None:
    """
    Check aurora conditions for every active subscription.

    Called by APScheduler every CHECK_INTERVAL_MINUTES, in three passes:

    1. Fetch expired cloud/AOD forecasts for all subscriptions in one batch,
       then score every subscription (static factors are cached on the row;
       OVATION and Kp behind their TTL caches).  A subscription with
       ``max_drive_minutes`` that could alert now also gets its reach sites
       scored (``reach.best_site``).
    2. Decide who is alerted (``_select_alerts``): per-subscription threshold
       and cooldown, then the per-recipient cap, which keeps only the
       best-scoring subscription of each recipient.  A fresh sighting nearby
       stands in for the threshold (``_seen_nearby``).
    3. Send the alerts and log one ``AlertLog`` snapshot per subscription (plus
       the site's snapshot for a reach alert that was sent).
    """
    log.info("Starting aurora check cycle.")
    db = next(get_db())
    try:
        # A closed account (opennight photos bar) gets no alerts, whatever switched
        # a subscription back on: a START reply, or the address added again.
        barred = select(Recipient.id).where(Recipient.barred_at.is_not(None))
        subs = (
            db.query(Subscription)
            .filter(
                Subscription.active.is_(True),
                # Off already; this holds even for a row switched on by hand.
                Subscription.removed_at.is_(None),
                or_(
                    Subscription.recipient_id.is_(None),
                    Subscription.recipient_id.not_in(barred),
                ),
            )
            .all()
        )
        log.info("Checking %d active subscription(s).", len(subs))

        try:
            # One batched Open-Meteo request for every location whose forecast
            # has expired; the checks below then read the cache.
            await checker.prefetch([(sub.lat, sub.lon) for sub in subs])
        except Exception as exc:
            log.warning(
                "Batched forecast fetch failed (%s); each check fetches its own.", exc
            )

        scored: list[_Scored] = []
        for sub in subs:
            try:
                result = await checker.check(
                    sub.lat,
                    sub.lon,
                    elevation_m=sub.elevation_m,
                    horizon_deg=sub.horizon_deg,
                )

                # Terrain is stored on the first check.  The Bortle class is a
                # local raster read, so the row follows a rebuilt raster.
                bortle = result.light_pollution.bortle
                if sub.elevation_m is None or sub.bortle != bortle:
                    if sub.elevation_m is None:
                        sub.elevation_m = result.terrain.elevation_m
                        sub.horizon_deg = result.terrain.horizon_deg
                    sub.bortle = bortle
                    db.commit()
                scored.append(_Scored(sub, result, await _reach_pick(db, sub, result)))
            except Exception:
                # First: after a failed write the row cannot be read until then.
                db.rollback()
                log.exception("Error processing subscription id=%d", sub.id)

        await _watch_scoring(len(subs), len(scored))

        sightings = _recent_sightings(db, utcnow())
        for entry in scored:
            if not entry.qualifies:
                entry.seen_km = _seen_nearby(entry, sightings)
        winners = _select_alerts(db, scored, utcnow())

        for entry in scored:
            sub, result, pick = entry.sub, entry.result, entry.pick
            try:
                should_alert = sub.id in winners
                log.info(
                    "sub=%d  score=%.1f  threshold=%.1f  alert=%s%s",
                    sub.id,
                    result.score.visibility_score,
                    sub.threshold,
                    should_alert,
                    f"  reach site={pick.site.id} score={pick.result.score.visibility_score:.1f}"
                    f" drive={pick.drive_minutes:.0f}min"
                    if pick
                    else f"  seen {entry.seen_km:.0f} km away"
                    if entry.seen_km is not None
                    else "",
                )

                delivery = None
                if should_alert:
                    # Cooldown starts on every attempt, failed or not: a failure
                    # is reported (log + ntfy), never retried each cycle, since an
                    # ambiguous inReach failure may still have been delivered.
                    # It is saved before the send: an alert whose record could
                    # not be saved afterwards (a locked database, a restart
                    # during the send) would go out again at the next check.
                    sub.last_alerted_at = utcnow()
                    stop_url = _stop_url(db, sub)
                    notify = _notifies(db, sub)
                    db.commit()
                    # The commit emptied the rows.  Read them again here, or
                    # the worker thread that names a reach site would, and
                    # leave the connection with a thread's 30 s lock wait.
                    db.refresh(sub)
                    if pick is not None:
                        db.refresh(pick.site)
                    delivery = await _send_alert(
                        sub, result.to_dict(), pick, entry.seen_km, stop_url, notify
                    )
                sent = delivery is not None and delivery.ok

                # The home snapshot is logged every cycle.  ``alerted`` marks the
                # snapshot a sent alert was about (a Y/N reply links to it): the
                # site's for a reach alert, else this one.
                about = home = _snapshot(sub, result, alerted=sent and pick is None)
                home.seen_km = entry.seen_km if sent else None
                db.add(home)
                if sent and pick is not None:
                    about = _snapshot(sub, pick.result, alerted=True, pick=pick)
                    db.add(about)
                if delivery is not None:
                    # What became of the attempt, on the snapshot it was about;
                    # a failed one has only the home snapshot.
                    about.delivery_status = delivery.status
                    about.delivery_error = (delivery.error or "")[:_ERROR_CHARS] or None
                    # Set when a phone's push service took the notification: it
                    # answers this alert, and marks it as shown (member.py).
                    about.push_key = delivery.push_key

                db.commit()

            except Exception:
                # First: after a failed write the row cannot be read until then.
                db.rollback()
                log.exception("Error processing subscription id=%d", sub.id)

    finally:
        db.close()

    log.info("Check cycle complete.")


async def _watch_scoring(active: int, scored: int) -> None:
    """
    Tell the host when the checks stop scoring, and when they score again.

    A check that cannot score (NOAA down, or a feed that stopped updating) sends
    no alert and logs no snapshot, so without this only the server's log says so.
    One notice per outage, to ``NTFY_URL``; nothing about any subscriber is in it.
    """
    global _unscored
    if scored:
        if _unscored >= _UNSCORED_CHECKS:
            await asyncio.to_thread(
                channels.notify_failure,
                f"{messages.NAME}: the checks score again. Alerts can go out.",
            )
        _unscored = 0
    elif active:
        _unscored += 1
        if _unscored == _UNSCORED_CHECKS:
            await asyncio.to_thread(
                channels.notify_failure,
                f"{messages.NAME}: the last {_UNSCORED_CHECKS} checks could score "
                "no place. No alert goes out until one does. Check the server log.",
            )


def _stop_url(db: Session, sub: Subscription) -> str | None:
    """
    Return the address that stops the alerts of *sub*'s recipient, if there is one.

    Only an email recipient has it, and only with the member page on.  The
    token in it is made for the first alert; the caller commits before it sends.
    """
    if not (settings.member_enabled and sub.channel == "email" and sub.recipient_id):
        return None
    who = db.query(Recipient).filter(Recipient.id == sub.recipient_id)
    who.filter(Recipient.unsubscribe_token.is_(None)).update(
        {Recipient.unsubscribe_token: new_token()}
    )
    token = who.with_entities(Recipient.unsubscribe_token).scalar()
    return f"{settings.public_base_url}/api/member/unsubscribe/{token}"


def _snapshot(
    sub: Subscription,
    result: CheckResult,
    *,
    alerted: bool,
    pick: reach.ReachPick | None = None,
) -> AlertLog:
    """
    Build the AlertLog row for a scored point (the home point, or a reach site).

    It holds the inputs the score used (visible aurora, sight-line cloud,
    altitude-gated moon), because the calibration fit trains on these columns.
    """
    b = result.bundle
    return AlertLog(
        subscription_id=sub.id,
        ovation_prob=b.ovation_prob,
        kp_index=b.kp_index,
        cloud_cover=b.cloud_cover,
        aod=b.aod,
        elevation_m=b.elevation_m,
        horizon_deg=b.horizon_deg,
        bortle=b.bortle,
        moon_illumination=b.moon_illumination,
        pwv_mm=b.pwv_mm,
        visibility_score=result.score.visibility_score,
        alerted=alerted,
        site=pick.site if pick else None,
    )


def _on_cooldown(sub: Subscription, now: dt.datetime) -> bool:
    cooldown = dt.timedelta(hours=settings.alert_cooldown_hours)
    return sub.last_alerted_at is not None and now - sub.last_alerted_at < cooldown


def _recipient_capped(
    db: Session, sub: Subscription, now: dt.datetime
) -> dt.datetime | None:
    """
    Return the recipient's last alert time while the per-recipient gap lasts, else None.

    The last alert time is taken over all its subscriptions, active or not.
    """
    last_sent = (
        db.query(func.max(Subscription.last_alerted_at))
        .filter(
            Subscription.channel == sub.channel, Subscription.recipient == sub.recipient
        )
        .scalar()
    )
    gap = dt.timedelta(hours=settings.recipient_alert_gap_hours)
    return last_sent if last_sent is not None and now - last_sent < gap else None


async def _reach_pick(
    db: Session, sub: Subscription, result: CheckResult
) -> reach.ReachPick | None:
    """
    Return the reach site worth driving to for *sub*, if any.

    Skipped when no alert could go out anyway (cooldown, recipient cap), so a
    blocked subscription costs no site scoring or weather requests.  A reach
    failure never costs the home alert: it is logged and the cycle carries on.
    """
    if not sub.max_drive_minutes:
        return None
    now = utcnow()
    if _on_cooldown(sub, now) or _recipient_capped(db, sub, now) is not None:
        return None
    try:
        return await reach.best_site(db, checker, sub, result)
    except Exception:
        db.rollback()  # first, as in check_all_subscriptions
        log.exception("Reach scoring failed for subscription id=%d", sub.id)
        return None


def _recent_sightings(
    db: Session, now: dt.datetime
) -> list[tuple[str | None, float, float]]:
    """
    Who saw the aurora within the last hour, and where: (recipient, lat, lon).

    A reply carries the time it was written, so it counts only when its alert
    is as recent: a Y at breakfast is about last night.

    The place is blurred to about 50 km, as for a public photo: with distances
    to the exact place, a member with a few places of their own could work out
    where someone lives.  A closed account's reports alert nobody.
    """
    barred = select(Recipient.address).where(Recipient.barred_at.is_not(None))
    rows = (
        db.query(Observation)
        .outerjoin(AlertLog, Observation.alert_log_id == AlertLog.id)
        .filter(
            Observation.saw_aurora.is_(True),
            Observation.source.in_(_SIGHTING_SOURCES),
            Observation.observed_at.between(now - _SIGHTING_AGE, now),
            or_(
                Observation.source.not_in(_REPLIES),
                AlertLog.checked_at >= now - _SIGHTING_AGE,
            ),
            Observation.recipient.is_not(None),
            Observation.recipient.not_in(barred),
        )
        .all()
    )
    found = []
    for obs in rows:
        # A report from one of their places has no coordinates of its own.
        at = obs if obs.lat is not None else obs.subscription
        if at is not None and at.lat is not None and at.lon is not None:
            found.append((obs.recipient, *photos.blur(at.lat, at.lon)))
    return found


def _seen_nearby(
    entry: _Scored, sightings: list[tuple[str | None, float, float]]
) -> float | None:
    """
    Km to the nearest sighting by someone else that *entry* wants to hear of, or None.

    The aurora is 100 km up or more, so people hundreds of km apart look at the
    same one.  The score may be too low where they see it; what a sighting
    cannot overrule is twilight or an overcast at the subscriber's own place.
    Someone with a sighting of their own among them has seen it, and is not told.
    """
    sub, result = entry.sub, entry.result
    if (
        not sub.sighting_km
        or result.score.f_dark < _DARK
        or result.bundle.cloud_cover >= _OVERCAST
        or any(who == sub.recipient for who, _, _ in sightings)
    ):
        return None
    near = [
        km
        for _, lat, lon in sightings
        if (km := lattice.haversine_km(sub.lat, sub.lon, lat, lon)) <= sub.sighting_km
    ]
    return min(near, default=None)


def _select_alerts(db: Session, scored: list[_Scored], now: dt.datetime) -> set[int]:
    """
    Ids of the subscriptions to alert this cycle.

    A subscription is a candidate when its score meets its threshold (or it has
    a reach site worth the drive, or a sighting nearby) and its own cooldown
    (``ALERT_COOLDOWN_HOURS``) has elapsed.  The per-recipient cap
    (``RECIPIENT_ALERT_GAP_HOURS``) then applies across all of a recipient's
    subscriptions, active or not: nothing is sent within the gap of that
    recipient's last alert, and of several candidates in one cycle only the
    best-scoring one is alerted (ties: the older subscription).  The others stay
    off cooldown, so they can alert once the gap has passed.  "Best-scoring" is
    by worth: the score, less the drive penalty for a reach site.
    """
    candidates: dict[tuple[str, str], list[_Scored]] = {}
    for entry in scored:
        if entry.qualifies and not _on_cooldown(entry.sub, now):
            candidates.setdefault((entry.sub.channel, entry.sub.recipient), []).append(
                entry
            )

    winners: set[int] = set()
    for (channel, _), cands in candidates.items():
        ids = [c.sub.id for c in cands]
        last_sent = _recipient_capped(db, cands[0].sub, now)
        if last_sent is not None:
            log.info(
                "Recipient cap: %d %s subscription(s) held back (sub ids %s); last alert %s UTC.",
                len(cands),
                channel,
                ids,
                last_sent.strftime("%H:%M"),
            )
            continue
        best = max(cands, key=lambda c: (c.worth, -c.sub.id)).sub
        winners.add(best.id)
        if len(cands) > 1:
            log.info(
                "Recipient cap: alerting sub=%d only; held back sub ids %s.",
                best.id,
                [i for i in ids if i != best.id],
            )
    return winners


async def _send_alert(
    sub: Subscription,
    d: dict,
    pick: reach.ReachPick | None = None,
    seen_km: float | None = None,
    stop_url: str | None = None,
    notify: bool = False,
) -> channels.Delivery:
    """
    Send the compact alert via the channel's Notifier: the one delivery call site.

    *d* is the home point's check payload.  With a reach *pick* the alert is
    about the site instead: its name, coordinates, drive time and chance, then
    the home chance.  *seen_km*: someone saw the aurora that far away.
    *stop_url*: from ``_stop_url``, for the channels that can offer it.
    *notify*: from ``_notifies``; the alert then goes out as the email and
    to the member's phones after it, and counts as sent if either went.  With
    the place's email off it goes to the phones, and by email only when no
    phone took it: an alert is never lost to a phone that is gone.
    """
    # A nickname of emoji alone would leave nothing in a text.
    home = (
        messages.to_compact_text(sub.nickname or "") and sub.nickname
    ) or sub.address
    if pick is None:
        body = messages.format_alert(
            home, d, messages.site_timezone(sub.lat, sub.lon), seen_km
        )
    else:
        site = pick.site
        # Naming the site may call the geocoder (once per site): off the loop.
        label = await asyncio.to_thread(reach.site_label, pick)
        body = messages.format_reach_alert(
            label,
            pick.result.to_dict(),
            home,
            d,
            pick.drive_minutes,
            messages.site_timezone(site.lat, site.lon),
            # Where to drive to: the road beside the grid node, when it is known.
            pick.road or (site.lat, site.lon),
        )

    push = None
    if notify and sub.email is False:
        push = await _push_alert(sub, body, notice=False)
        if push.ok:
            return replace(push, push_key=push.message_id)

    # Sends are blocking HTTP calls; keep them off the event loop.
    mail = await asyncio.to_thread(
        channels.deliver,
        sub.channel,
        sub.recipient,
        messages.ALERT_SUBJECT,
        body,
        stop_url,
    )
    if not notify:
        return mail
    # The notification goes last.  Its key is stored with the snapshot, right
    # after this returns: a phone that shows it, or answers it, must not get
    # there while the mail is still on its way.  With the mail gone the alert
    # went, so a phone that did not take it is no failure to tell the host of.
    push = push or await _push_alert(sub, body, notice=not mail.ok)
    errors = [
        f"{name}: {tried.error or 'failed'}"
        for name, tried in (("notification", push), ("email", mail))
        if not tried.ok
    ]
    return channels.Delivery(
        ok=push.ok or mail.ok,
        # "sent" when either of the two left this server.
        message_id=mail.message_id or push.message_id,
        # Names the one that did not go, beside a status that may say "sent".
        error="; ".join(errors) or None,
        push_key=push.message_id,
    )


async def _push_alert(
    sub: Subscription, body: str, *, notice: bool
) -> channels.Delivery:
    return await asyncio.to_thread(
        channels.deliver,
        channels.PushNotifier.channel,
        sub.recipient,
        *messages.format_notification(body),
        notice=notice,
    )


def _notifies(db: Session, sub: Subscription) -> bool:
    """
    Whether an alert for *sub* also goes to its member's phones.

    An email place with "App" on (``Subscription.notify``), whose
    member has a device that its push service still knows, on a server that
    has the keys to send with.
    """
    if sub.channel != channels.EmailNotifier.channel or sub.notify is False:
        return False
    if not settings.push_enabled:
        # Devices from before the keys were taken out: a notification that is
        # only logged must not make a mail that failed count as sent.
        return False
    return (
        db.query(PushDevice.id)
        .filter(
            PushDevice.recipient_id == sub.recipient_id, PushDevice.gone_at.is_(None)
        )
        .first()
        is not None
    )
