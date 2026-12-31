"""
Recording and linking ground-truth aurora observations for calibration.

An :class:`~opennight.db.Observation` is a labelled data point: did a user actually
see the aurora at a place and time?  To be useful for the calibration fit, each
label needs the *factor vector* that was present when it was made.  We don't
re-fetch that (conditions drift); instead we link the observation to the nearest
``AlertLog`` snapshot, since the check loop logs one snapshot per cycle per
subscription regardless of whether an alert fired.

Three linking strategies:

* **reply** – a "Y/N" reply (SMS, email, or an inReach message via the
  mailbox) answers a specific alert, so we link to the snapshot of the alert
  that was sent to that recipient.  ``AlertLog.alerted`` marks exactly that
  snapshot: the per-recipient send cap (``cycle._select_alerts``) sends one
  alert per recipient per cycle, for its best-scoring location, and only that
  location's snapshot is flagged.  So the reply goes to the newest alerted
  snapshot across all the recipient's subscriptions, unless a later alert
  failed (``_replied_alert_snapshot``).
  For a reach alert the alerted snapshot is the suggested site's (``site_id``
  set), so the reply labels the site, and the observation takes its lat/lon.
* **nearest** – an unsolicited report at some ``observed_at`` links to the
  closest snapshot in time (alerted or not) within a tolerance window.  One
  that names its own place is not about that snapshot, and waits like "later".
* **later** – a report at a place the server does not check has no snapshot.
  It is stored with its coordinates, and ``backfill.link_pending`` (the
  server's daily job, or ``opennight import --pending``) reconstructs the
  conditions and links it.

A caller that knows which alert an answer is about (the member page, for the
site of a reach alert) passes that snapshot as ``alert``.

In each case a recipient has one label per snapshot: a newer answer replaces
the older one, however each arrived, or the fit would count that snapshot twice.

Datetimes are normalised to naive UTC to match the rest of the DB (see the
datetime-hygiene item in docs/roadmap.md).
"""

import datetime as dt

from sqlalchemy import func
from sqlalchemy.orm import Query, Session

from opennight import photos
from opennight.db import AlertLog, Observation, Subscription, utcnow

# How far from observed_at a snapshot may be and still be considered the same
# night's conditions.
_LINK_WINDOW = dt.timedelta(hours=3)
# How far back from when it was written a reply may reach to find its alert.
_REPLY_WINDOW = dt.timedelta(hours=24)
# How far a reply's own time may lie before its alert: a sender's clock can be slow.
_CLOCK_SLACK = dt.timedelta(minutes=5)

_YES = {"y", "yes", "yeah", "yep", "yup", "saw", "seen", "visible", "1"}
_NO = {"n", "no", "nope", "nada", "nothing", "clouds", "cloudy", "0"}


def parse_reply(body: str) -> bool | None:
    """
    Interpret an inbound SMS body as saw-aurora yes/no.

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
        when = when.astimezone(dt.UTC).replace(tzinfo=None)
    return when


def _subscription_ids(
    db: Session, *, subscription_id: int | None, recipient: str | None
) -> list[int]:
    if subscription_id is not None:
        return [subscription_id]
    if recipient is not None:
        return [
            s.id
            for s in db.query(Subscription)
            .filter(Subscription.recipient == recipient)
            .all()
        ]
    return []


def nearest_snapshot(
    db: Session, sub_ids: list[int], observed_at: dt.datetime
) -> AlertLog | None:
    """Closest AlertLog (any outcome) to *observed_at* within _LINK_WINDOW."""
    if not sub_ids:
        return None
    # Home snapshots only: a reach-site snapshot (site_id set) describes a place
    # tens of km away and exists only for cycles that alerted on it.
    rows = db.query(AlertLog).filter(
        AlertLog.subscription_id.in_(sub_ids),
        AlertLog.site_id.is_(None),
        AlertLog.checked_at.between(
            observed_at - _LINK_WINDOW, observed_at + _LINK_WINDOW
        ),
    )
    return min(rows, key=lambda r: abs(r.checked_at - observed_at), default=None)


def _replied_alert_snapshot(
    db: Session, sub_ids: list[int], replied_at: dt.datetime
) -> AlertLog | None:
    """
    Return the snapshot of the alert a Y/N reply answers, within _REPLY_WINDOW before it.

    It is the newest alerted snapshot over all of the recipient's subscriptions
    (the per-recipient cap sends, and flags, one per cycle).  None if a later
    alert failed before the reply was written: a send that timed out may still
    have arrived, so the reply could be about either, and must not replace the
    older alert's label.  Only the newest attempt's time is kept
    (``Subscription.last_alerted_at``): a failed one that another attempt has
    followed by the time the reply is read goes unnoticed.
    """
    if not sub_ids:
        return None
    # A reply written in the last minutes before the next alert (which comes at
    # least RECIPIENT_ALERT_GAP_HOURS after its own) and read after it goes to
    # that next one.  Rarer than a slow clock and a quick reply, which look the same.
    until = replied_at + _CLOCK_SLACK
    snapshot = (
        db.query(AlertLog)
        .filter(
            AlertLog.subscription_id.in_(sub_ids),
            AlertLog.alerted.is_(True),
            # Not the clock: a mailbox can be read days after the reply was written.
            AlertLog.checked_at.between(replied_at - _REPLY_WINDOW, until),
        )
        .order_by(AlertLog.checked_at.desc(), AlertLog.id.desc())
        .first()
    )
    # Set on every attempt, before the send; that cycle's snapshot is logged after it.
    last_attempt = (
        db.query(func.max(Subscription.last_alerted_at))
        .filter(Subscription.id.in_(sub_ids))
        .scalar()
    )
    if snapshot and last_attempt and snapshot.checked_at < last_attempt <= until:
        return None
    return snapshot


def same_hour(
    db: Session,
    recipient: str | None,
    lat: float | None,
    lon: float | None,
    when: dt.datetime,
) -> Query[Observation]:
    """
    Select the recipient's reports from somewhere else about one sky, newest first.

    The archives are hourly and take the hour at or before a time
    (openmeteo.hour_index), so one clock hour at one place is one sky.
    """
    hour = when.replace(minute=0, second=0, microsecond=0)
    return (
        db.query(Observation)
        .filter(
            Observation.recipient == recipient,
            Observation.subscription_id.is_(None),
            Observation.lat == lat,
            Observation.lon == lon,
            Observation.observed_at >= hour,
            Observation.observed_at < hour + dt.timedelta(hours=1),
        )
        .order_by(Observation.id.desc())
    )


class HasPhoto(Exception):
    """A new report would take the place of one that has a photo."""


def record_observation(
    db: Session,
    *,
    saw_aurora: bool,
    observed_at: dt.datetime | None = None,
    recipient: str | None = None,
    subscription_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    intensity: int | None = None,
    clouds: str | None = None,
    source: str = "report_api",
    note: str | None = None,
    place: str | None = None,
    link: str = "nearest",
    alert: AlertLog | None = None,
    new: bool = False,
) -> Observation:
    """
    Persist an observation, linking it to the best AlertLog snapshot.

    *recipient* is the subscriber's address as stored on ``Subscription``.

    *link* selects the strategy: ``"reply"`` links to the snapshot of the alert
    last sent to the recipient (for Y/N answers); ``"nearest"`` links to the
    closest snapshot in time to *observed_at* (for unsolicited reports);
    ``"later"`` links to nothing yet (a report at *lat*, *lon*, named *place*,
    where nothing is logged).  *alert* names the snapshot instead, when the
    caller knows which alert the answer is about.

    A recipient's second answer for the same snapshot updates the first one:
    one snapshot gives one label, and the newest answer wins ("Y", then "N,
    sorry, it was clouds"), whether it came as a reply or as a report.  A
    "nearest" report that names its own place (*lat*, *lon*) is always a new
    row, linked to nothing yet.  A "later" report replaces the recipient's
    earlier one at the same coordinates in the same clock hour, which is one
    reconstructed snapshot.

    *new*: the answer is a report of its own, not a correction of the earlier
    one.  When that one has a photo, nothing is stored and ``HasPhoto`` is
    raised: the photo shows the earlier answer, and would stay on this one.
    """
    observed_at = _naive_utc(observed_at)
    if link == "reply":  # the sender's clock may be ahead
        observed_at = min(observed_at, utcnow())
    sub_ids = _subscription_ids(
        db, subscription_id=subscription_id, recipient=recipient
    )

    snapshot = earlier = None
    names_place = lat is not None or lon is not None
    mine = (
        db.query(Observation)
        .filter(Observation.recipient == recipient)
        .order_by(Observation.id.desc())
    )
    if link == "later":
        # Never a subscription's snapshot: this is somewhere else.
        earlier = same_hour(db, recipient, lat, lon, observed_at).first()
    elif alert is not None or link == "reply" or not names_place:
        # A "nearest" report that names its own place is not about any snapshot
        # logged here: it waits for its own (backfill.link_pending).
        find = _replied_alert_snapshot if link == "reply" else nearest_snapshot
        snapshot = alert or find(db, sub_ids, observed_at)
        if snapshot is not None and not names_place:
            earlier = mine.filter(Observation.alert_log_id == snapshot.id).first()
    if earlier:
        if new and earlier.photo:
            raise HasPhoto
        # A Y/N that agrees adds nothing: it has no strength, note or time looked.
        if link != "reply" or saw_aurora != earlier.saw_aurora:
            earlier.saw_aurora, earlier.observed_at = saw_aurora, observed_at
            earlier.intensity, earlier.note = intensity, note
            earlier.clouds = clouds
            earlier.source = source
            db.commit()
            # Read again after the commit: the photo may have been shared meanwhile.
            if earlier.photo_public_at is not None:
                photos.refresh()  # the list says what was seen, and when
        return earlier

    # An answer to a reach alert labels the site that was suggested: the linked
    # snapshot carries that site's factors, and the observation its position.
    # (Only an alert's snapshot has a site: "nearest" finds home snapshots.)
    if snapshot is not None and snapshot.site is not None and not names_place:
        lat, lon = snapshot.site.lat, snapshot.site.lon

    obs = Observation(
        observed_at=observed_at,
        saw_aurora=saw_aurora,
        intensity=intensity,
        clouds=clouds,
        source=source,
        note=note,
        recipient=recipient,
        lat=lat,
        lon=lon,
        place=place,
        subscription_id=subscription_id
        or (snapshot.subscription_id if snapshot else None),
        alert_log_id=snapshot.id if snapshot else None,
    )
    db.add(obs)
    db.commit()
    db.refresh(obs)
    return obs
