"""
The check cycle: score every subscription, decide who is alerted, send, log.

The scheduler (``main.py``) runs ``check_all_subscriptions`` every
CHECK_INTERVAL_MINUTES.  An alert goes out when a subscription's score meets its
threshold AND its cooldown has elapsed, through its channel
(``channels.deliver``: Twilio SMS, email or Garmin inReach).  A recipient with
several subscriptions gets at most one alert per RECIPIENT_ALERT_GAP_HOURS, for
the best-scoring location.  A subscription with ``max_drive_minutes`` also
scores nearby sites and alerts on one that is worth the drive (``reach.py``).

Elevation and horizon are fetched once on the first check and cached in the
database row so subsequent checks only hit the dynamic-data APIs (OVATION, Kp,
weather, AOD).  The Bortle class is read from the local raster every check.
"""

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from opennight import channels, messages, reach
from opennight.checker import AuroraChecker, CheckResult
from opennight.config import settings
from opennight.db import AlertLog, Recipient, Subscription, get_db, utcnow

log = logging.getLogger(__name__)

checker = AuroraChecker()


@dataclass
class _Scored:
    """
    One subscription's result for the cycle.

    *pick* is a reach site that is worth the drive (reach.py), in which case the
    alert is about that site.
    """

    sub: Subscription
    result: CheckResult
    pick: reach.ReachPick | None = None

    @property
    def qualifies(self) -> bool:
        # A pick already meets the threshold after its drive penalty.
        return (
            self.pick is not None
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
       best-scoring subscription of each recipient.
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
                log.exception(
                    "Error processing subscription id=%d (%s)", sub.id, sub.address
                )
                db.rollback()

        winners = _select_alerts(db, scored, utcnow())

        for entry in scored:
            sub, result, pick = entry.sub, entry.result, entry.pick
            try:
                should_alert = sub.id in winners
                log.info(
                    "sub=%d  %s  score=%.1f  threshold=%.1f  alert=%s%s",
                    sub.id,
                    sub.address,
                    result.score.visibility_score,
                    sub.threshold,
                    should_alert,
                    f"  reach site={pick.site.grid_key} score={pick.result.score.visibility_score:.1f}"
                    f" drive={pick.drive_minutes:.0f}min"
                    if pick
                    else "",
                )

                sent = False
                if should_alert:
                    sent = (await _send_alert(sub, result.to_dict(), pick)).ok
                    # Cooldown starts on every attempt, failed or not: a failure
                    # is reported (log + ntfy), never retried each cycle, since an
                    # ambiguous inReach failure may still have been delivered.
                    sub.last_alerted_at = utcnow()

                # The home snapshot is logged every cycle.  ``alerted`` marks the
                # snapshot a sent alert was about (a Y/N reply links to it): the
                # site's for a reach alert, else this one.
                db.add(_snapshot(sub, result, alerted=sent and pick is None))
                if sent and pick is not None:
                    db.add(_snapshot(sub, pick.result, alerted=True, pick=pick))

                db.commit()

            except Exception:
                log.exception(
                    "Error processing subscription id=%d (%s)", sub.id, sub.address
                )
                db.rollback()

    finally:
        db.close()

    log.info("Check cycle complete.")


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
        log.exception(
            "Reach scoring failed for subscription id=%d (%s)", sub.id, sub.address
        )
        db.rollback()
        return None


def _select_alerts(db: Session, scored: list[_Scored], now: dt.datetime) -> set[int]:
    """
    Ids of the subscriptions to alert this cycle.

    A subscription is a candidate when its score meets its threshold (or it has
    a reach site worth the drive) and its own cooldown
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
    sub: Subscription, d: dict, pick: reach.ReachPick | None = None
) -> channels.Delivery:
    """
    Send the compact alert via the channel's Notifier: the one delivery call site.

    *d* is the home point's check payload.  With a reach *pick* the alert is
    about the site instead: its name, coordinates, drive time and chance, then
    the home chance.
    """
    if pick is None:
        body = messages.format_alert(
            sub.address, d, messages.site_timezone(sub.lat, sub.lon)
        )
    else:
        site = pick.site
        # Naming the site may call the geocoder (once per site): off the loop.
        label = await asyncio.to_thread(reach.site_label, pick)
        body = messages.format_reach_alert(
            label,
            pick.result.to_dict(),
            sub.address,
            d,
            pick.drive_minutes,
            messages.site_timezone(site.lat, site.lon),
            # Where to drive to: the road beside the grid node, when it is known.
            pick.road or (site.lat, site.lon),
        )
    # Sends are blocking HTTP calls; keep them off the event loop.
    return await asyncio.to_thread(
        channels.deliver, sub.channel, sub.recipient, messages.ALERT_SUBJECT, body
    )
