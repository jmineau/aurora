"""
Aurora Alert Server – FastAPI application entry point.

Endpoints
---------
POST   /subscribe                  – add a recipient (phone, email or inReach token) + locations
DELETE /unsubscribe/{recipient}    – deactivate all subscriptions for a recipient
GET    /subscriptions/{recipient}  – list active subscriptions
GET    /check?lat=&lon=            – ad-hoc visibility check at a coordinate
POST   /report                     – ground-truth sighting
POST   /sms/inbound                – Twilio webhook for SMS Y/N replies
GET    /pairings                   – inReach conversations waiting for /subscribe
GET    /health                     – scheduler, channel and calibration status
GET    /                           – public dashboard (public_api.py; JSON under /api/public/)
GET    /admin                      – admin page (admin.py; off unless ADMIN_PASSWORD is set)
GET    /account                    – member page (member.py; off unless PUBLIC_BASE_URL is set)

The APScheduler background job fires every CHECK_INTERVAL_MINUTES and loops
over every active Subscription.  If the composite visibility score meets the
user's threshold AND the cooldown period has elapsed, an alert goes out through
the subscription's channel (``notify.deliver``: Twilio SMS, email or Garmin inReach).
A recipient with several subscriptions gets at most one alert per
RECIPIENT_ALERT_GAP_HOURS, for the best-scoring location.  A subscription with
``max_drive_minutes`` also scores nearby sites and alerts on one that is worth
the drive (``reach.py``).
With IMAP configured a second job polls the aurora mailbox (``inbox.py``).
Once a day another gives reports made away from any subscription their
conditions (``backfill.pending_job``).

Elevation and horizon are fetched once on the first check and cached in the
database row so subsequent checks only hit the dynamic-data APIs (OVATION, Kp,
weather, AOD).  The Bortle class is read from the local raster every check.
"""

import asyncio
import datetime as dt
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import cast
from xml.sax.saxutils import escape as xml_escape

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.security import HTTPBasicCredentials
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from aurora import admin, backfill, inbox, member, messages, notify, public_api, reach
from aurora.aurora import AuroraChecker, CheckResult
from aurora.config import settings
from aurora.db import (
    AlertLog,
    InReachConversation,
    Subscription,
    get_db,
    init_db,
    recipient_for,
    utcnow,
)
from aurora.feedback import parse_reply, record_observation
from aurora.geocoding import geocode, init_cache
from aurora.inreach import find_conversation
from aurora.sms import sms_keyword, validate_twilio_signature

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
log = logging.getLogger(__name__)

checker = AuroraChecker()
scheduler = AsyncIOScheduler()


# ── Scheduled job ─────────────────────────────────────────────────────────────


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
        subs = db.query(Subscription).filter(Subscription.active.is_(True)).all()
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
) -> notify.Delivery:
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
        notify.deliver, sub.channel, sub.recipient, messages.ALERT_SUBJECT, body
    )


# ── App lifespan (startup / shutdown) ─────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the database, geocode cache, and background scheduler."""
    init_db()
    init_cache()
    scheduler.add_job(
        check_all_subscriptions,
        "interval",
        minutes=settings.check_interval_minutes,
        id="aurora_check",
        replace_existing=True,
        # APScheduler skips a run that starts over 1 s late by default; a stalled
        # Pi would then lose a whole cycle.  Run late instead, missed runs as one.
        misfire_grace_time=None,
        coalesce=True,
        # The first check at start-up, not one interval later.
        next_run_time=dt.datetime.now(dt.UTC),
    )
    # Reports at places the server does not check get their conditions from the
    # archives.  At noon, server time: away from the nights the checks matter.
    scheduler.add_job(
        backfill.pending_job,
        "cron",
        hour=12,
        id="link_pending",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    if settings.imap_enabled:
        scheduler.add_job(
            inbox.poll_job,
            "interval",
            seconds=settings.imap_poll_seconds,
            id="imap_poll",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    log.info(
        "Aurora alert server started – checking every %d min.",
        settings.check_interval_minutes,
    )
    for channel, enabled in notify.enabled_channels().items():
        if not enabled:
            log.warning(
                "Channel %r not configured – collect-only: alerts are logged, not sent.",
                channel,
            )
    if settings.imap_enabled:
        log.info(
            "Polling mailbox %s every %d s.",
            settings.imap_user,
            settings.imap_poll_seconds,
        )
    yield
    scheduler.shutdown(wait=False)
    log.info("Scheduler stopped.")


app = FastAPI(
    title="Aurora Alert Server",
    version="1.0.0",
    description=(
        "Alerts subscribers (SMS or Garmin inReach) when aurora viewing conditions are favourable "
        "based on OVATION, cloud cover, AOD, Kp, moon phase, light pollution, "
        "terrain, and precipitable water vapour."
    ),
    lifespan=lifespan,
    # The OpenAPI pages are served below, on the guarded legacy router.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# The JSON API that predates the dashboard (it returns recipients and inReach
# tokens) and the OpenAPI pages.  Open on a private instance; with
# ADMIN_PASSWORD set every route on this router needs admin credentials.
# /health, /sms/inbound (Twilio-signed) and the public dashboard are not on it.
legacy = APIRouter(dependencies=[Depends(admin.require_admin_if_enabled)])

# Web front end: the public dashboard (/, /api/public/*), the admin page
# (/admin, /api/admin/*; 404 unless ADMIN_PASSWORD is set) and the member page
# (/account, /api/member/*; 404 unless PUBLIC_BASE_URL is set).  They reach the
# checker and scheduler through app.state rather than importing this module.
app.state.checker = checker
app.state.scheduler = scheduler
app.include_router(public_api.router)
app.include_router(admin.router)
app.include_router(member.open)
app.include_router(member.router)
public_api.mount_static(app)


# ── Request / response schemas ────────────────────────────────────────────────


class SubscribeRequest(BaseModel):
    """
    Body for POST /subscribe.

    SMS (the default): ``{"phone": "+12125551234", ...}`` or
    ``{"channel": "sms", "recipient": "+12125551234", ...}``.
    inReach: ``{"channel": "inreach", "recipient": "<token>", ...}``.
    """

    channel: str = notify.DEFAULT_CHANNEL
    """Delivery channel: "sms" (default), "email" or "inreach"."""

    recipient: str | None = None
    """Channel address: E.164 phone for sms, an address for email, the extId token for inreach."""

    phone: str | None = None
    """Phone number in E.164 format (SMS shorthand for recipient)."""

    locations: list[str]
    """One or more place names or "lat,lon" strings."""

    threshold: float = 30.0
    """Visibility score (0–100) that must be met to trigger an alert."""

    max_drive_minutes: int | None = None
    """Reach: also consider sites within this many minutes' drive of each
    location (the home point) and alert on the best one.  Omit or 0 for none."""

    @field_validator("max_drive_minutes")
    @classmethod
    def validate_max_drive_minutes(cls, v: int | None) -> int | None:
        if v is None or v == 0:
            return None
        if not 0 < v <= reach.MAX_DRIVE_MINUTES:
            raise ValueError(
                f"max_drive_minutes must be between 0 and {reach.MAX_DRIVE_MINUTES}."
            )
        return v

    @field_validator("channel")
    @classmethod
    def validate_channel(cls, v: str) -> str:
        v = v.strip().lower()
        notify.get_notifier(v)  # raises ValueError for an unknown channel
        return v

    @model_validator(mode="after")
    def validate_recipient(self) -> "SubscribeRequest":
        if self.recipient is None:
            if self.phone is None:
                raise ValueError("Give a recipient (or phone, for SMS).")
            if self.channel != "sms":
                raise ValueError("phone is only for channel 'sms'; use recipient.")
            self.recipient = self.phone
        self.recipient = notify.normalize_recipient(self.channel, self.recipient)
        if self.channel == "sms":
            self.phone = self.recipient
        return self

    @field_validator("threshold")
    @classmethod
    def validate_threshold(cls, v: float) -> float:
        if not 0.0 <= v <= 100.0:
            raise ValueError("Threshold must be between 0 and 100.")
        return v


class SubscriptionOut(BaseModel):
    """Serialised Subscription row returned from the API."""

    id: int
    channel: str
    recipient: str
    phone: str | None
    """Same as recipient for SMS subscriptions, else null."""
    address: str
    lat: float
    lon: float
    threshold: float
    active: bool
    elevation_m: float | None
    horizon_deg: float | None
    bortle: float | None
    max_drive_minutes: int | None = None
    """Reach radius in minutes of driving; null when reach is off."""

    model_config = {"from_attributes": True}


class ReportRequest(BaseModel):
    """Body for POST /report – a ground-truth aurora sighting (or non-sighting)."""

    saw_aurora: bool
    """True if the aurora was visible, False if it wasn't."""

    phone: str | None = None
    """Phone of a subscriber, used to link the report to their check snapshots."""

    recipient: str | None = None
    """Any subscriber address (phone or inReach token); alternative to phone."""

    location: str | None = None
    """Place name or "lat,lon" where the observation was made (for ad-hoc reports)."""

    observed_at: dt.datetime | None = None
    """When it was observed (UTC). Defaults to now."""

    intensity: int | None = None
    """Optional strength: 0 nothing, 1 faint/camera, 2 visible glow, 3 bright."""

    note: str | None = None

    @field_validator("intensity")
    @classmethod
    def validate_intensity(cls, v: int | None) -> int | None:
        if v is not None and not 0 <= v <= 3:
            raise ValueError("intensity must be between 0 and 3.")
        return v


class ObservationOut(BaseModel):
    """Serialised Observation row."""

    id: int
    observed_at: dt.datetime
    saw_aurora: bool
    intensity: int | None
    source: str
    recipient: str | None
    lat: float | None
    lon: float | None
    subscription_id: int | None
    alert_log_id: int | None

    model_config = {"from_attributes": True}


class PendingPairingOut(BaseModel):
    """
    An inReach conversation with the aurora mailbox that no subscription uses yet.

    Subscribe with ``channel="inreach"`` and ``recipient`` = ``token`` (or
    ``conversation_key``).
    """

    conversation_key: str
    token: str = Field(validation_alias="latest_token")
    sender: str | None
    last_message: str | None
    first_seen_at: dt.datetime | None
    last_seen_at: dt.datetime | None

    model_config = {"from_attributes": True}


# ── Endpoints ─────────────────────────────────────────────────────────────────


@legacy.post(
    "/subscribe",
    response_model=list[SubscriptionOut],
    status_code=status.HTTP_201_CREATED,
    summary="Subscribe a phone (SMS) or inReach to aurora alerts at one or more locations.",
)
def subscribe(req: SubscribeRequest, db: Session = Depends(get_db)):
    # The stored recipient may differ from what was typed: an inReach token is
    # resolved to its (stable) conversation key.
    try:
        recipient = notify.get_notifier(req.channel).register_recipient(
            db,
            cast(str, req.recipient),  # set by validate_recipient
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # Geocode first: nothing is written (no write lock held) during a slow lookup.
    places: list[tuple[str, float, float]] = []
    for address in req.locations:
        try:
            places.append((address, *geocode(address)))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    owner = recipient_for(db, req.channel, recipient)
    created = [
        Subscription(
            channel=req.channel,
            recipient=recipient,
            recipient_id=owner.id,
            address=address,
            lat=lat,
            lon=lon,
            threshold=req.threshold,
            max_drive_minutes=req.max_drive_minutes,
        )
        for address, lat, lon in places
    ]
    db.add_all(created)
    db.commit()
    for sub in created:
        db.refresh(sub)
    return created


def _recipient_key(db: Session, recipient: str) -> str:
    """
    Return a recipient in its stored form.

    A pasted Garmin reply link becomes its token, and a known inReach token
    becomes its conversation key; an email address is lower-cased; anything else
    (a phone number) is unchanged.
    """
    if "@" in recipient:
        return recipient.strip().lower()
    value = notify.extract_token(recipient) or recipient
    conv = find_conversation(db, value)
    return conv.conversation_key if conv else value


@legacy.delete(
    "/unsubscribe/{recipient}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Deactivate all subscriptions for a recipient (phone number, email address or inReach token).",
)
def unsubscribe(recipient: str, db: Session = Depends(get_db)):
    subs = (
        db.query(Subscription)
        .filter(
            Subscription.recipient == _recipient_key(db, recipient),
            Subscription.active.is_(True),
        )
        .all()
    )
    if not subs:
        raise HTTPException(
            status_code=404,
            detail="No active subscriptions found for this recipient.",
        )
    for sub in subs:
        sub.active = False
    db.commit()


@legacy.get(
    "/subscriptions/{recipient}",
    response_model=list[SubscriptionOut],
    summary="List active subscriptions for a recipient (phone number or inReach token).",
)
def get_subscriptions(recipient: str, db: Session = Depends(get_db)):
    return (
        db.query(Subscription)
        .filter(
            Subscription.recipient == _recipient_key(db, recipient),
            Subscription.active.is_(True),
        )
        .all()
    )


@legacy.get(
    "/check",
    summary="Check current aurora viewing conditions at a coordinate.",
    description=(
        "Returns all factor values and the composite visibility score. "
        "Useful for exploring conditions at a location before subscribing."
    ),
)
async def check_conditions(lat: float, lon: float):
    try:
        result = await checker.check(lat, lon)
        return result.to_dict()
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Upstream API error: {exc}"
        ) from exc


@legacy.post(
    "/report",
    response_model=ObservationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Report whether the aurora was actually visible (ground truth for calibration).",
)
def report_observation(req: ReportRequest, db: Session = Depends(get_db)):
    """
    Record a ground-truth sighting used to calibrate the model.

    Provide *phone* or *recipient* (to link to a subscriber's check snapshots)
    and/or *location*.  The observation is linked to the nearest logged snapshot so it
    carries the factor vector that was present at the time.
    """
    lat = lon = None
    if req.location:
        try:
            lat, lon = geocode(req.location)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    obs = record_observation(
        db,
        saw_aurora=req.saw_aurora,
        observed_at=req.observed_at,
        recipient=_recipient_key(db, req.recipient) if req.recipient else req.phone,
        lat=lat,
        lon=lon,
        intensity=req.intensity,
        note=req.note,
        source="report_api",
        link="nearest",
    )
    return obs


@app.post(
    "/sms/inbound",
    summary="Twilio inbound-SMS webhook: capture Y/N replies to alerts as labels.",
    include_in_schema=False,
)
async def sms_inbound(request: Request, From: str = Form(""), Body: str = Form("")):
    """
    Handle a subscriber's SMS: carrier keywords, then Y/N replies as labels.

    Twilio POSTs form-encoded data here.  STOP-type keywords deactivate (never
    delete) every SMS subscription for the number, START/UNSTOP reactivate them
    (YES too, but only when all are stopped, since YES is otherwise a "saw it"
    reply), and HELP gets a one-line description.  Anything else is classified
    as saw/didn't-see and linked to the most recent alert sent to that number.
    Responds with TwiML so Twilio can relay a confirmation back to the user.
    """
    form = await request.form()
    signature = request.headers.get("X-Twilio-Signature", "")
    if not validate_twilio_signature(str(request.url), dict(form), signature):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature.")

    keyword = sms_keyword(Body)
    db = next(get_db())
    try:
        subs = (
            db.query(Subscription)
            .filter(Subscription.channel == "sms", Subscription.recipient == From)
            .all()
        )
        if keyword == "stop":
            for sub in subs:
                sub.active = False
            db.commit()
            log.info(
                "SMS opt-out from %s: %d subscription(s) deactivated.", From, len(subs)
            )
            # Twilio sends its own STOP confirmation; reply with nothing.
            return _twiml(None)
        if keyword == "start" or (
            keyword == "yes" and subs and not any(s.active for s in subs)
        ):
            for sub in subs:
                sub.active = True
            db.commit()
            log.info(
                "SMS opt-in from %s: %d subscription(s) reactivated.", From, len(subs)
            )
            return _twiml(None)
        if keyword == "help":
            return _twiml(
                "Aurora alerts: texts when the aurora may be visible. "
                "Reply Y/N after an alert, STOP to end, START to resume."
            )

        saw = parse_reply(Body)
        if saw is None:
            return _twiml(
                "Sorry, I didn't catch that. Reply Y if you saw the aurora or N if you didn't."
            )
        record_observation(
            db,
            saw_aurora=saw,
            recipient=From,
            source="sms_reply",
            link="reply",
        )
    finally:
        db.close()

    # GSM-7 only: every confirmation is billed as an outbound SMS segment.
    return _twiml(
        "Thanks - logged that you saw it!"
        if saw
        else "Thanks - logged. Better luck next time!"
    )


def _twiml(message: str | None) -> Response:
    """Return a TwiML reply with an optional message (escaped)."""
    body = f"<Message>{xml_escape(message)}</Message>" if message else ""
    return Response(
        content=f"<Response>{body}</Response>", media_type="application/xml"
    )


@legacy.get(
    "/pairings",
    response_model=list[PendingPairingOut],
    summary="inReach conversations with the aurora mailbox that await /subscribe.",
)
def list_pairings(db: Session = Depends(get_db)):
    subscribed = db.query(Subscription.recipient).filter(
        Subscription.channel == notify.InReachNotifier.channel,
        Subscription.active.is_(True),
    )
    return (
        db.query(InReachConversation)
        .filter(InReachConversation.conversation_key.not_in(subscribed))
        .order_by(InReachConversation.last_seen_at.desc())
        .all()
    )


@legacy.get("/openapi.json", include_in_schema=False)
def openapi_schema():
    return app.openapi()


@legacy.get("/docs", include_in_schema=False)
def docs():
    return get_swagger_ui_html(openapi_url="/openapi.json", title=app.title)


app.include_router(legacy)


@app.get("/health", summary="Server health and scheduler status.")
def health(credentials: HTTPBasicCredentials | None = Depends(admin._basic)):
    # With an admin password set, strangers learn only that the server is up.
    if settings.admin_enabled and not admin.is_admin(credentials):
        return {"status": "ok"}
    cal = checker.calibration
    return {
        "status": "ok",
        "scheduler_running": scheduler.running,
        "check_interval_minutes": settings.check_interval_minutes,
        # {channel: True if it really sends, False if collect-only (logs only)}
        "channels": notify.enabled_channels(),
        "mailbox_enabled": settings.imap_enabled,
        "ntfy_enabled": bool(settings.ntfy_url),
        "calibration": (
            {
                "active": True,
                "n_samples": cal.n_samples,
                "n_positive": cal.n_positive,
                "trained_at": cal.trained_at,
            }
            if cal is not None
            else {"active": False}
        ),
    }


# ── CLI entry point ────────────────────────────────────────────────────────────


def start() -> None:
    """Entry point for the `aurora-server` console script."""
    uvicorn.run("aurora.main:app", host=settings.host, port=settings.port, reload=False)


if __name__ == "__main__":
    start()
