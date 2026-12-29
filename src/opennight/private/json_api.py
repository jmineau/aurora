"""
The private JSON API, and Twilio's webhook for SMS replies.

    POST   /subscribe                  add a recipient (phone, email or inReach token) + locations
    DELETE /unsubscribe/{recipient}    deactivate all subscriptions for a recipient
    GET    /subscriptions/{recipient}  list active subscriptions
    GET    /check?lat=&lon=            ad-hoc visibility check at a coordinate
    POST   /report                     ground-truth sighting
    GET    /pairings                   inReach conversations waiting for /subscribe
    GET    /docs, /openapi.json        the OpenAPI pages
    POST   /sms/inbound                Twilio webhook for SMS Y/N replies

Two routers.  ``legacy`` predates the dashboard and returns recipients and
inReach tokens: it is open on a private instance, and with ADMIN_PASSWORD set
every route on it needs admin credentials.  ``unguarded`` holds only the webhook,
which checks Twilio's signature instead.
"""

import datetime as dt
import logging
from typing import cast
from xml.sax.saxutils import escape as xml_escape

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.openapi.docs import get_swagger_ui_html
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from opennight import channels, lattice
from opennight.channels.inreach import find_conversation
from opennight.channels.sms import sms_keyword, validate_twilio_signature
from opennight.db import InReachConversation, Subscription, get_db, recipient_for
from opennight.geocoding import geocode
from opennight.messages import NAME
from opennight.observations import parse_reply, record_observation
from opennight.private import admin

log = logging.getLogger(__name__)

legacy = APIRouter(dependencies=[Depends(admin.require_admin_if_enabled)])
unguarded = APIRouter()


# ── Request / response schemas ────────────────────────────────────────────────


class SubscribeRequest(BaseModel):
    """
    Body for POST /subscribe.

    SMS (the default): ``{"phone": "+12125551234", ...}`` or
    ``{"channel": "sms", "recipient": "+12125551234", ...}``.
    inReach: ``{"channel": "inreach", "recipient": "<token>", ...}``.
    """

    channel: str = channels.DEFAULT_CHANNEL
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
        if not 0 < v <= lattice.MAX_DRIVE_MINUTES:
            raise ValueError(
                f"max_drive_minutes must be between 0 and {lattice.MAX_DRIVE_MINUTES}."
            )
        return v

    @field_validator("channel")
    @classmethod
    def validate_channel(cls, v: str) -> str:
        v = v.strip().lower()
        channels.get_notifier(v)  # raises ValueError for an unknown channel
        return v

    @model_validator(mode="after")
    def validate_recipient(self) -> "SubscribeRequest":
        if self.recipient is None:
            if self.phone is None:
                raise ValueError("Give a recipient (or phone, for SMS).")
            if self.channel != "sms":
                raise ValueError("phone is only for channel 'sms'; use recipient.")
            self.recipient = self.phone
        self.recipient = channels.normalize_recipient(self.channel, self.recipient)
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
        recipient = channels.get_notifier(req.channel).register_recipient(
            db,
            cast(str, req.recipient),  # set by validate_recipient
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if req.channel == channels.EmailNotifier.channel:
        admin.refuse_undoable(db, recipient)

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
    value = channels.extract_token(recipient) or recipient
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
async def check_conditions(request: Request, lat: float, lon: float):
    try:
        result = await request.app.state.checker.check(lat, lon)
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
    and/or *location*.  Without a location the observation is linked to the nearest
    logged snapshot so it carries the factor vector that was present at the time;
    with one it waits for the conditions at that place to be reconstructed.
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


@unguarded.post(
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
    A number with no subscription, active or stopped, gets no answer at all.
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
        if not subs:
            # A wrong number or a stranger: each answer is a billed SMS to someone
            # who never opted in, and a "Y" would be nobody's label.
            return _twiml(None)
        if keyword == "start" or (keyword == "yes" and not any(s.active for s in subs)):
            for sub in subs:
                # A place taken off the member page stays off.
                sub.active = sub.removed_at is None
            db.commit()
            log.info(
                "SMS opt-in from %s: %d subscription(s) reactivated.", From, len(subs)
            )
            return _twiml(None)
        if keyword == "help":
            return _twiml(
                f"{NAME} aurora alerts: texts when the aurora may be visible. "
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
        Subscription.channel == channels.InReachNotifier.channel,
        Subscription.active.is_(True),
    )
    return (
        db.query(InReachConversation)
        .filter(InReachConversation.conversation_key.not_in(subscribed))
        .order_by(InReachConversation.last_seen_at.desc())
        .all()
    )


@legacy.get("/openapi.json", include_in_schema=False)
def openapi_schema(request: Request):
    return request.app.openapi()


@legacy.get("/docs", include_in_schema=False)
def docs(request: Request):
    return get_swagger_ui_html(openapi_url="/openapi.json", title=request.app.title)
