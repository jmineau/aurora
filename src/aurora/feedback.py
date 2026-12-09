"""Recording and linking ground-truth aurora observations for calibration.

An :class:`~aurora.db.Observation` is a labelled data point: did a user actually
see the aurora at a place and time?  To be useful for the calibration fit, each
label needs the *factor vector* that was present when it was made.  We don't
re-fetch that (conditions drift); instead we link the observation to the nearest
``AlertLog`` snapshot, since the check loop logs one snapshot per cycle per
subscription regardless of whether an alert fired.

Two linking strategies:

* **reply** – a "Y/N" reply (SMS, email, or an inReach message via the
  mailbox) answers a specific alert, so we link to the snapshot of the alert
  that was sent to that recipient.  ``AlertLog.alerted`` marks exactly that
  snapshot: the per-recipient send cap (``main._select_alerts``) sends one
  alert per recipient per cycle, for its best-scoring location, and only that
  location's snapshot is flagged.  So the reply goes to the newest alerted
  snapshot across all the recipient's subscriptions; if the cap is off and
  several locations alerted in the same cycle, to the best-scoring of them.
  For a reach alert the alerted snapshot is the suggested site's (``site_id``
  set), so the reply labels the site, and the observation takes its lat/lon.
* **nearest** – an unsolicited report at some ``observed_at`` links to the
  closest snapshot in time (alerted or not) within a tolerance window.

Datetimes are normalised to naive UTC to match the rest of the DB (see the
datetime-hygiene item in docs/roadmap.md).
"""

import datetime as dt

from sqlalchemy.orm import Session

from aurora.db import AlertLog, Observation, Subscription, utcnow

# How far from observed_at a snapshot may be and still be considered the same
# night's conditions.
_LINK_WINDOW = dt.timedelta(hours=3)
# How far back an SMS reply may reach to find the alert it is answering.
_REPLY_WINDOW = dt.timedelta(hours=24)
# Alerted snapshots this close to the newest one belong to the same check cycle
# (a cycle's snapshots are written seconds apart; cycles are >= minutes apart).
_SAME_CYCLE = dt.timedelta(minutes=5)

_YES = {"y", "yes", "yeah", "yep", "yup", "saw", "seen", "visible", "1"}
_NO = {"n", "no", "nope", "nada", "nothing", "clouds", "cloudy", "0"}


def parse_reply(body: str) -> bool | None:
    """Interpret an inbound SMS body as saw-aurora yes/no.

    Returns True for an affirmative, False for a negative, None if the message
    can't be classified (caller should ask the user to reply Y or N).
    """
    if not body:
        return None
    first = body.strip().lower().split()
    if not first:
        return None
    token = first[0].strip(".!,;:")
    if token in _YES:
        return True
    if token in _NO:
        return False
    return None


def _naive_utc(when: dt.datetime | None) -> dt.datetime:
    """Return *when* as naive UTC; default to now if None."""
    if when is None:
        return utcnow()
    if when.tzinfo is not None:
        when = when.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return when


def _subscription_ids(
    db: Session, *, subscription_id: int | None, recipient: str | None
) -> list[int]:
    if subscription_id is not None:
        return [subscription_id]
    if recipient is not None:
        return [
            s.id for s in db.query(Subscription).filter(Subscription.recipient == recipient).all()
        ]
    return []


def _nearest_snapshot(
    db: Session, sub_ids: list[int], observed_at: dt.datetime
) -> AlertLog | None:
    """Closest AlertLog (any outcome) to *observed_at* within _LINK_WINDOW."""
    if not sub_ids:
        return None
    # Home snapshots only: a reach-site snapshot (site_id set) describes a place
    # tens of km away and exists only for cycles that alerted on it.
    rows = (
        db.query(AlertLog)
        .filter(AlertLog.subscription_id.in_(sub_ids), AlertLog.site_id.is_(None))
        .all()
    )
    best: AlertLog | None = None
    best_delta = _LINK_WINDOW.total_seconds()
    for row in rows:
        if row.checked_at is None:
            continue
        delta = abs((row.checked_at - observed_at).total_seconds())
        if delta <= best_delta:
            best, best_delta = row, delta
    return best


def _replied_alert_snapshot(db: Session, sub_ids: list[int]) -> AlertLog | None:
    """The snapshot of the alert a Y/N reply answers, within _REPLY_WINDOW.

    That is the newest alerted snapshot over all of the recipient's
    subscriptions.  With the per-recipient cap there is one per cycle.  Without
    it (``RECIPIENT_ALERT_GAP_HOURS=0``) several locations can alert together;
    the reply is then attributed to the best-scoring one, the place the
    recipient most likely went.
    """
    if not sub_ids:
        return None
    cutoff = utcnow() - _REPLY_WINDOW
    alerted = (
        db.query(AlertLog)
        .filter(
            AlertLog.subscription_id.in_(sub_ids),
            AlertLog.alerted.is_(True),
            AlertLog.checked_at >= cutoff,
        )
        .order_by(AlertLog.checked_at.desc(), AlertLog.id.desc())
        .all()
    )
    if not alerted:
        return None
    newest = alerted[0].checked_at
    same_cycle = [r for r in alerted if newest - r.checked_at <= _SAME_CYCLE]
    # max() keeps the first of equal scores: the newest row.
    return max(same_cycle, key=lambda r: r.visibility_score or 0.0)


def record_observation(
    db: Session,
    *,
    saw_aurora: bool,
    observed_at: dt.datetime | None = None,
    phone: str | None = None,
    recipient: str | None = None,
    subscription_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    intensity: int | None = None,
    source: str = "report_api",
    note: str | None = None,
    link: str = "nearest",
) -> Observation:
    """Persist an observation, linking it to the best AlertLog snapshot.

    *recipient* is the subscriber's channel address (phone number or inReach
    token); *phone* is accepted as a synonym for SMS callers and is also stored
    in the ``phone`` column.

    *link* selects the strategy: ``"reply"`` links to the snapshot of the alert
    last sent to the recipient (for Y/N answers); ``"nearest"`` links to the
    closest snapshot in time to *observed_at* (for unsolicited reports).
    """
    observed_at = _naive_utc(observed_at)
    recipient = recipient or phone
    sub_ids = _subscription_ids(db, subscription_id=subscription_id, recipient=recipient)

    if link == "reply":
        snapshot = _replied_alert_snapshot(db, sub_ids)
    else:
        snapshot = _nearest_snapshot(db, sub_ids, observed_at)

    # A reply to a reach alert labels the site that was suggested: the linked
    # snapshot carries that site's factors, and the observation its position.
    if link == "reply" and snapshot is not None and snapshot.site is not None and lat is None and lon is None:
        lat, lon = snapshot.site.lat, snapshot.site.lon

    obs = Observation(
        observed_at=observed_at,
        saw_aurora=saw_aurora,
        intensity=intensity,
        source=source,
        note=note,
        phone=phone,
        recipient=recipient,
        lat=lat,
        lon=lon,
        subscription_id=subscription_id or (snapshot.subscription_id if snapshot else None),
        alert_log_id=snapshot.id if snapshot else None,
    )
    db.add(obs)
    db.commit()
    db.refresh(obs)
    return obs
