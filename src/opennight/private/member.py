"""
The member page: a subscriber signs in with a mailed code and changes their own alerts.

    GET   /account                         the page (static HTML)
    GET   /account/observations            the page of all my reports (static HTML)
    POST  /api/member/code                 mail me a sign-in code
    POST  /api/member/signin               trade the code for my sign-in token
    GET   /api/member/me                   my address and subscriptions
    PATCH /api/member/subscriptions/{id}   threshold, drive limit, channels, on or off
    POST  /api/member/observations         I looked, at one of my places or elsewhere: saw it or not
    GET   /api/member/observations         all my reports, for the map and the table
    PUT   /api/member/observations/{id}/photo     my photo of that night (JPEG); also GET, DELETE
    PUT   /api/member/observations/{id}/photo/public   show it to everyone; DELETE stops
    POST  /api/member/pause                turn all my subscriptions off
    POST  /api/member/token                new token; every other browser is signed out
    POST  /api/member/email                mail a confirm link to a new address
    POST  /api/member/email/confirm        the new address agrees: change it
    POST  /api/member/email/undo           the old address takes the change back
    POST  /api/member/unsubscribe/{token}  the link in an alert email: turn that member's alerts off
    POST  /api/member/push                 show my alerts on this phone or browser; also GET
    POST  /api/member/push/this            my devices, and which of them this browser is
    DELETE /api/member/push/{id}           stop showing them on one device
    POST  /api/member/push/test            send my devices a test notification
    POST  /api/member/push/shown           a phone says it showed a notification (its key in the body)
    POST  /api/member/push/answer          saw it or not, from a notification (its key in the body)

**Off by default.**  With ``PUBLIC_BASE_URL`` unset every route here answers 404.

There are no passwords.  The page mails a short code to the address and trades
it for the member's token.  The code works for a few minutes and a few tries;
the token is never mailed.  The page's script keeps the token in the browser
and sends it as ``Authorization: Bearer``; no cookie, so another site cannot
act as the member.  Why is in docs/service-design.md.

Two routers.  ``router`` needs a valid token and every query on it filters on
that member's ``Recipient.id`` (observations, which have none, on the member's
address).  ``unguarded`` needs none: the page itself, which
holds no data, the code request, which holds none either (it says when no
alerts go to an address, a few times a day), the
sign-in, which needs the code, the confirmation and the undo of an email
change, which need the token mailed to the new and to the old address, the
link in an alert email, whose token can only stop the alerts, and the two
routes a notification's one-time key opens: its phone says it was shown, and
its member says whether they saw the aurora, as a "Y" or "N" by text does.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import secrets
import time
from pathlib import Path
from typing import Annotated, Literal, cast
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    field_validator,
    model_validator,
)
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Query, Session
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm.query import RowReturningQuery
from starlette.requests import ClientDisconnect

from opennight import channels, lattice, messages, observations, photos
from opennight.channels.email import normalize_address
from opennight.channels.push import are_device_keys, is_push_service
from opennight.config import settings
from opennight.db import (
    AlertLog,
    Observation,
    PushDevice,
    ReachSite,
    Recipient,
    Subscription,
    get_db,
    new_token,
    utcnow,
)
from opennight.factors.weather import ARCHIVE_START
from opennight.geocoding import needs_search
from opennight.private import admin
from opennight.public.common import (
    CONTENT_SECURITY_POLICY,
    STATIC_DIR,
    Budget,
    locate,
    too_many,
    visitor,
)
from opennight.score import _darkness

log = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False)
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # The token of an email-change link is in the fragment, which is never sent; this covers the rest.
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
}

# The code request is open to anyone who can reach the server, and the confirm
# link of an email change goes to an address a member typed.  Each of those
# mails comes out of the allowance the alerts need: a sign-in code once a
# minute and twenty times a day per address (ten for one visitor), a confirm link once an hour per
# member and address while the last one still works, and one cap on both for
# the whole server (5 a minute, 100 a day).  A member's confirm links have an
# allowance of their own under that cap, or one sign-in could use it all up
# and stop everyone's codes.
# shortcut: in memory, so all of them reset on restart; move to the database if a restart is ever used to get around them.
_LINK_GAP_S = 3600.0
_link_sent: dict[str, float] = {}
_CONFIRMS_PER_DAY = 10  # tries, sent or not
_confirms_sent: dict[str, Budget] = {}  # by member id
_code_sent: dict[str, Budget] = {}
# One visitor can have half of an address's codes sent, and try 20 codes a day, so
# one who knows a member's address cannot keep them from signing in.
_CODES_PER_DAY = 20
_CODES_PER_VISITOR = 10
_TRIES_PER_VISITOR = 20
_MAX_TRIERS = 10_000  # visitors remembered; past it the first is forgotten
_tried: dict[str, Budget] = {}  # by visitor
_link_budget = Budget(per_minute=5, per_day=100, per_visitor=30)
# How often the code request says that no alerts go to an address.  Past it
# the answer is the one a member gets, so it no longer tells them apart.
_no_alerts_budget = Budget(per_minute=5, per_day=50, per_visitor=10)
# A sign-in code: six of the letters and digits that are not read as each
# other (no 0 O, 1 I L), so about 9e8 of them.  With five tries a code and the
# limits above, guessing one is out of reach.
_CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_TTL = dt.timedelta(minutes=15)
_CODE_TRIES = 5
CODE_ANSWER = (
    "If this server knows that address, a sign-in code is on its way. "
    f"It works for {_CODE_TTL.seconds // 60} minutes. A new one can be sent after a minute."
)
NO_ALERTS = (
    "No alerts go to that address, so no code was sent. "
    "Use the address your alerts or your invite came to."
)
_BAD_CODE = "That code is wrong or too old. Ask for a new one."
EMAIL_ANSWER = (
    "A confirmation link is on its way to that address. It is sent at most "
    "once an hour. Your alerts keep going to the old address until the link "
    "is opened and confirmed."
)
_CONFIRM_TTL = dt.timedelta(hours=24)
# How long the old address can take a change back.  No second change in that
# time, or whoever made the first could put the undo out of reach.
_UNDO_TTL = dt.timedelta(days=7)
_DEAD_LINK = "That link has been used or is too old."
# How long the site an alert sent them to is offered for a report, and how old a
# night at a place of theirs may be to go on what was logged there.
_REPORT_WINDOW = dt.timedelta(days=7)
# A phone's clock may be a little ahead of the server's.
_CLOCK_SLACK = dt.timedelta(minutes=5)
# Place names typed into a report go to Nominatim, which allows one request a second.
_place_budget = Budget(per_minute=10, per_day=200)
# How many the page of all reports gets.
_ALL_REPORTS = 1000
# A photo: what the page's 2400 px JPEG comes to, with room.  photo.js has
# the same number.
_PHOTO_BYTES = 3_000_000
# 600 MB a member at most.
_PHOTOS_PER_MEMBER = 200
# How long a photo's body may take to arrive.
_PHOTO_SECONDS = 60
# How many places a member's page may hold.
_MAX_PLACES = 5
# How many "worth the drive" alerts the page offers as places to report at.
_LAST_SITES = 5
# How long after its alert a report at the alert's site may be: that night.
_ALERT_NIGHT = dt.timedelta(hours=12)
# Phones and browsers one member's notifications go to.
_MAX_DEVICES = 10
# Shared by all members: a test is one request to a push service per device.
_push_test_budget = Budget(per_minute=10, per_day=200)
# A test mail goes out through the account that sends the alerts, which has its
# own limits: a member gets a few a day.
_email_test_budget = Budget(per_minute=5, per_day=50, per_visitor=5)
# The two routes a notification's key opens, for every phone together.
_shown_budget = Budget(per_minute=120, per_day=5000, per_visitor=500)
_answer_budget = Budget(per_minute=30, per_day=1000, per_visitor=100)


def reset() -> None:
    """Forget when links and codes were sent (tests)."""
    _link_sent.clear()
    _confirms_sent.clear()
    _code_sent.clear()
    _tried.clear()
    _link_budget._calls.clear()
    _no_alerts_budget._calls.clear()
    _place_budget._calls.clear()
    for budget in (
        _push_test_budget,
        _email_test_budget,
        _shown_budget,
        _answer_budget,
    ):
        budget._calls.clear()


# ── Who is asking ─────────────────────────────────────────────────────────────


def require_enabled() -> None:
    """404 when the member page is not configured."""
    if not settings.member_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def require_member(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Recipient:
    """404 when the member page is not configured, 401 without a valid token."""
    require_enabled()
    member = (
        db.query(Recipient)
        .filter(
            Recipient.manage_token == credentials.credentials,
            # A closed account has no valid token, whatever route gave it one.
            Recipient.barred_at.is_(None),
        )
        .first()
        if credentials
        else None
    )
    if member is None:
        raise _signed_out()
    return member


def _signed_out() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Sign in with a code from your email.",
        headers=_NO_STORE | {"WWW-Authenticate": "Bearer"},
    )


_NO_PENDING = {
    Recipient.pending_address: None,
    Recipient.pending_token: None,
    Recipient.pending_expires_at: None,
}
_NO_UNDO = {
    Recipient.undo_address: None,
    Recipient.undo_token: None,
    Recipient.undo_expires_at: None,
}
_NO_CODE: dict = {
    Recipient.signin_code: None,
    Recipient.signin_expires_at: None,
    Recipient.signin_tries: None,
}


def _write(db: Session, member: Recipient, values: dict) -> bool:
    """
    Change *member*'s row, but only if its sign-in token is still the one read.

    A request reads the row and writes it in separate steps, and another
    request can finish in between.  A confirm, an undo and "Sign out everywhere else" each
    replace the token, so a write that was decided before one of them does
    nothing after it, and the caller refuses.  Call it before this request
    commits anything: a commit makes ``member`` read the row again.
    """
    return bool(
        db.query(Recipient)
        .filter(
            Recipient.id == member.id,
            Recipient.manage_token == member.manage_token,
        )
        .update(values)
    )


def _no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


unguarded = APIRouter(dependencies=[Depends(require_enabled)])
router = APIRouter(
    prefix="/api/member",
    tags=["member"],
    dependencies=[Depends(require_member), Depends(_no_store)],
)


# ── Schemas ───────────────────────────────────────────────────────────────────

# An id in a path: a larger one does not fit SQLite's integer, and the query fails.
RowId = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


class EmailIn(BaseModel):
    email: str = Field(max_length=254)


class SignInRequest(EmailIn):
    code: str = Field(max_length=40)
    """As mailed; case, spaces and the hyphen do not matter."""


class MailedOut(BaseModel):
    detail: str


class ConfirmRequest(BaseModel):
    token: str = Field(max_length=100)


class SubscriptionOut(BaseModel):
    id: int
    address: str
    """The place as it was typed when subscribing."""
    nickname: str | None
    """What the member calls it; shown instead of the address."""
    lat: float
    lon: float
    threshold: float
    max_drive_minutes: int | None
    sighting_km: int | None
    active: bool
    notify: bool
    """"App": its alerts go to my devices, when I have one."""
    email: bool
    """"Email": its alerts go to my address.  They do anyway while no device gets them."""
    score: float | None
    """The last check's score there; None when that was over an hour ago."""


def _one_line(value: str | None) -> str | None:
    return " ".join(value.split()) or None if value else None


Nickname = Annotated[str | None, Field(max_length=40), AfterValidator(_one_line)]
"""What a member calls a place; empty is none."""


class Spot(BaseModel):
    """Where a suggested place is, so that its name is not looked up again."""

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


def _not_only_a_date(value: object) -> object:
    # It would be read as midnight, an hour nobody gave.
    if isinstance(value, str) and len(value.strip()) <= len("2026-01-15"):
        raise ValueError("Give a date and a time.")
    return value


LookedAt = Annotated[dt.datetime, BeforeValidator(_not_only_a_date)]
"""When they looked.  A time without a UTC offset is the local time at the place."""


class AnswerIn(BaseModel):
    """What the member saw: the part of a report they can correct later."""

    model_config = {"str_strip_whitespace": True}

    saw_aurora: bool
    intensity: int | None = Field(default=None, ge=0, le=3)
    """0 nothing, 1 faint or camera only, 2 visible glow, 3 bright."""
    clouds: Literal["clear", "partly", "cloudy"] | None = None
    """The sky as they saw it."""
    note: str | None = Field(default=None, max_length=500)


class ObservationIn(AnswerIn):
    subscription_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    """The place: one of the member's own subscriptions, or"""
    alert_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    """the site one of their "worth the drive" alerts sent them to, or"""
    location: str | None = Field(default=None, min_length=2, max_length=200)
    """a place name or "lat,lon" anywhere else."""
    spot: Spot | None = None
    """Where ``location`` is, when it was picked from the suggestions."""
    observed_at: LookedAt

    @model_validator(mode="after")
    def _one_place(self) -> ObservationIn:
        places = (self.subscription_id, self.alert_id, self.location)
        if sum(p is not None for p in places) != 1:
            raise ValueError("Give subscription_id, alert_id or location: one of them.")
        return self


class EditIn(AnswerIn):
    """A corrected report.  Only one from somewhere else takes the time and the place."""

    location: str | None = Field(default=None, min_length=2, max_length=200)
    spot: Spot | None = None
    observed_at: LookedAt | None = None
    """Left out, as is the place, when it stays."""


class SkyOut(BaseModel):
    """What the snapshot an observation is linked to says about the sky."""

    score: float | None
    """The visibility score, 0 to 100; none for a reconstructed snapshot."""
    cloud_cover: float | None
    """Percent."""
    kp_index: float | None
    moon_illumination: float | None
    """0 to 1, and 0 while the moon is down."""
    reconstructed: bool
    """True when it was looked up later in the archives, not logged that night."""


class ObservationOut(BaseModel):
    observed_at: dt.datetime
    """UTC, with its offset."""
    timezone: str | None
    """IANA zone of the place, to show the time in; None without coordinates."""
    place: str
    """The place as the member typed it, in the report or when subscribing, or the site an alert sent them to."""
    nickname: str | None
    """What the member calls their place at that spot."""
    saw_aurora: bool
    intensity: int | None
    clouds: str | None
    note: str | None
    linked: bool
    """False while a report waits for its conditions."""
    lat: float | None
    lon: float | None
    """Where they stood: the report's own place, else the subscription's."""
    sky: SkyOut | None
    """None while not linked."""
    elsewhere: bool
    """Not put on what was logged at a place of theirs: its time and place can be corrected."""
    id: int
    photo: bool | None
    """Whether the report has a photo; None when this server keeps no photos."""
    public: bool
    """Whether the member shows that photo to everyone."""


class AlertedSiteOut(BaseModel):
    id: int
    """The ``alert_id`` to report with."""
    place: str
    sent_at: dt.datetime
    """UTC, with its offset."""
    timezone: str | None
    """IANA zone of the site."""


class MemberOut(BaseModel):
    channel: str
    address: str
    subscriptions: list[SubscriptionOut]
    alerted_sites: list[AlertedSiteOut]
    """Where the member's "worth the drive" alerts of the last 7 days sent them, newest first."""
    photos: bool
    """Whether this server keeps photos: the report form then takes one."""
    push_key: str | None = None
    """The key a browser needs to turn notifications on; None when this server sends none."""
    has_device: bool = False
    """Whether a phone or browser of mine gets notifications: "App" is then a channel."""
    is_admin: bool = False
    """True for the member ADMIN_EMAIL names: the page then links to /admin."""


# At 0 a place alerts as often as the cooldown allows, by day too: a score of 0
# meets it.  Lower than this is left to the host's own sign-in, for a drill.
MIN_THRESHOLD = 1.0


class SubscriptionPatch(BaseModel):
    """Only the fields that are sent change.  The defaults are never applied."""

    threshold: float = Field(default=30.0, ge=0, le=100)
    max_drive_minutes: int | None = Field(
        default=None, ge=0, le=lattice.MAX_DRIVE_MINUTES
    )
    """Reach radius in minutes of driving; null or 0 turns reach off."""
    sighting_km: int | None = Field(default=None, ge=0, le=500)
    """Also alert when someone sees the aurora this near; null or 0 turns it off."""
    active: bool = True
    notify: bool = True
    """Show this place's alerts on my devices."""
    email: bool = True
    """Mail this place's alerts to me.  One of the two stays on."""
    nickname: Nickname = None
    """Null or empty takes it away."""

    @field_validator("max_drive_minutes", "sighting_km")
    @classmethod
    def _zero_is_off(cls, v: int | None) -> int | None:
        return v or None

    @field_validator("sighting_km")
    @classmethod
    def _no_finer_than_known(cls, v: int | None) -> int | None:
        # A sighting's place is only known to about 50 km (photos.blur).
        return v and max(v, 50)


class PlaceIn(BaseModel):
    place: str = Field(min_length=1, max_length=200)
    """A town, an address, or "lat,lon"."""
    spot: Spot | None = None
    """Where it is, when it was picked from the suggestions."""
    nickname: Nickname = None
    active: bool = True
    """Off for a place to report from, without alerts."""


class TokenOut(BaseModel):
    token: str


class PushKeysIn(BaseModel):
    p256dh: str = Field(min_length=1, max_length=200)
    auth: str = Field(min_length=1, max_length=100)


class DeviceIn(BaseModel):
    """What the browser's push service gave the page: a ``PushSubscription`` as JSON."""

    endpoint: str = Field(min_length=1, max_length=2000)
    keys: PushKeysIn
    subscription_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    """The place "App" was added from: it turns on there, not at every place."""


class DeviceOut(BaseModel):
    id: int
    label: str
    """Such as "Chrome on Android", from the browser that registered it."""
    created_at: dt.datetime
    last_sent_at: dt.datetime | None
    """UTC, with its offset: when a push service last took a notification for it."""
    gone: bool
    """Its push service no longer knows it: notifications must be turned on again there."""


class DevicesOut(BaseModel):
    devices: list[DeviceOut]
    this: int | None = None
    """The device of the browser that asked, when it is on the list."""


class EndpointIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2000)


# As long as db.new_token() makes them, with room to spare.  In the body, never
# in the address: the server's access log keeps addresses.
PushKey = Annotated[str, Field(min_length=1, max_length=100)]


class PushShownIn(BaseModel):
    key: PushKey


class PushAnswerIn(BaseModel):
    key: PushKey
    saw_aurora: bool


def _subscription_out(db: Session, sub: Subscription) -> SubscriptionOut:
    last = (
        db.query(AlertLog)
        .filter(
            AlertLog.subscription_id == sub.id,
            AlertLog.site_id.is_(None),
            AlertLog.checked_at >= utcnow() - dt.timedelta(hours=1),
        )
        .order_by(AlertLog.checked_at.desc())
        .first()
    )
    return SubscriptionOut(
        id=sub.id,
        address=sub.address,
        nickname=sub.nickname,
        lat=sub.lat,
        lon=sub.lon,
        score=last.visibility_score if last else None,
        threshold=sub.threshold,
        max_drive_minutes=sub.max_drive_minutes,
        sighting_km=sub.sighting_km,
        active=bool(sub.active),
        notify=sub.notify is not False,
        email=sub.email is not False,
    )


def _member_out(db: Session, member: Recipient) -> MemberOut:
    subs = (
        db.query(Subscription)
        .filter(
            Subscription.recipient_id == member.id, Subscription.removed_at.is_(None)
        )
        .order_by(Subscription.id)
    )
    return MemberOut(
        channel=member.channel,
        address=member.address,
        subscriptions=[_subscription_out(db, s) for s in subs],
        alerted_sites=[
            AlertedSiteOut(
                id=alert.id,
                place=_site_name(site),
                sent_at=alert.checked_at.replace(tzinfo=dt.UTC),
                timezone=messages.site_timezone(site.lat, site.lon),
            )
            for alert, site in _site_alerts(db, member).limit(_LAST_SITES)
        ],
        photos=bool(settings.photo_dir),
        push_key=settings.vapid_public_key or None,
        has_device=_live_devices(db, member).first() is not None,
        is_admin=admin.is_admin_member(member),
    )


def _live_devices(db: Session, member: Recipient) -> Query[PushDevice]:
    return db.query(PushDevice).filter(
        PushDevice.recipient_id == member.id, PushDevice.gone_at.is_(None)
    )


def _site_name(site: ReachSite) -> str:
    return site.name or f"{site.lat:.2f}, {site.lon:.2f}"


def _site_alerts(
    db: Session, member: Recipient
) -> RowReturningQuery[tuple[AlertLog, ReachSite]]:
    """Select the member's "worth the drive" alerts of the last 7 days, newest first."""
    return (
        db.query(AlertLog, ReachSite)
        .join(Subscription, AlertLog.subscription_id == Subscription.id)
        .join(ReachSite, AlertLog.site_id == ReachSite.id)
        .filter(
            Subscription.recipient_id == member.id,
            AlertLog.alerted.is_(True),
            AlertLog.checked_at >= utcnow() - _REPORT_WINDOW,
        )
        .order_by(AlertLog.checked_at.desc(), AlertLog.id.desc())
    )


def _spot_key(lat: float, lon: float) -> str:
    return f"{lat:.3f},{lon:.3f}"


def _observations_out(db: Session, member: Recipient) -> list[ObservationOut]:
    # An observation has no recipient_id: a member's own are the ones under
    # their address, which _move keeps in step with the Recipient row.
    rows = (
        db.query(Observation, Subscription, AlertLog, ReachSite)
        .outerjoin(Subscription, Observation.subscription_id == Subscription.id)
        # An answer to a "worth the drive" alert is about the site, not home.
        .outerjoin(AlertLog, Observation.alert_log_id == AlertLog.id)
        .outerjoin(ReachSite, AlertLog.site_id == ReachSite.id)
        .filter(
            Observation.recipient == member.address,
            # A reply that found no alert has neither, and never will.
            or_(Observation.alert_log_id.is_not(None), Observation.lat.is_not(None)),
        )
        .order_by(Observation.observed_at.desc(), Observation.id.desc())
        .limit(_ALL_REPORTS)
    )
    # A report at a place's own coordinates has its name.  So has one in the same
    # 0.001 degree square, a spot on the page's map (keyOf in account.js): it may
    # have been made before the place was named, or added.
    nicknames: dict[str | tuple[float, float], str | None] = {}
    for s in (
        db.query(Subscription)
        .filter(
            Subscription.recipient_id == member.id, Subscription.removed_at.is_(None)
        )
        .order_by(Subscription.id)
    ):
        nicknames[(s.lat, s.lon)] = s.nickname
        nicknames.setdefault(_spot_key(s.lat, s.lon), s.nickname)
    out = []
    for obs, home, logged, site in rows:
        # A report elsewhere, and an answer about a site, carry their own place.
        lat, lon = obs.lat, obs.lon
        if lat is None and home is not None:
            lat, lon = home.lat, home.lon
        out.append(
            ObservationOut(
                observed_at=obs.observed_at.replace(tzinfo=dt.UTC),
                timezone=None if lat is None else messages.site_timezone(lat, lon),
                # "?": a row put in by hand with a snapshot and no place.
                # Its own coordinates before home's name: POST /report with a
                # place links to home's sky, and the dot is not at home.
                place=obs.place
                or (site and _site_name(site))
                or (f"{obs.lat:.2f}, {obs.lon:.2f}" if obs.lat is not None else None)
                or (home and home.address)
                or "?",
                nickname=None
                if lat is None or lon is None
                else nicknames.get((lat, lon), nicknames.get(_spot_key(lat, lon))),
                saw_aurora=obs.saw_aurora,
                intensity=obs.intensity,
                clouds=obs.clouds,
                note=obs.note,
                linked=logged is not None,
                lat=lat,
                lon=lon,
                elsewhere=_elsewhere(obs),
                id=obs.id,
                photo=obs.photo is not None if settings.photo_dir else None,
                public=obs.photo_public_at is not None,
                sky=logged
                and SkyOut(
                    score=logged.visibility_score,
                    cloud_cover=logged.cloud_cover,
                    kp_index=logged.kp_index,
                    moon_illumination=logged.moon_illumination,
                    reconstructed=bool(logged.backfilled),
                ),
            )
        )
    return out


def _locate(place: str, spot: Spot | None) -> tuple[float, float]:
    """Coordinates of a place a member picked or typed; 422 when there is no such place."""
    if spot is not None and place.strip():
        return spot.lat, spot.lon
    # Coordinates and a full plus code are not searched for, so they are never held up.
    if needs_search(place):
        wait = _place_budget.take()
        if wait is not None:
            raise too_many(wait, "place searches")
    return locate(place)


def _own_subscription(
    db: Session, member: Recipient, subscription_id: int
) -> Subscription:
    """Return the member's subscription with that id, or raise the 404."""
    sub = (
        db.query(Subscription)
        .filter(
            Subscription.id == subscription_id,
            Subscription.recipient_id == member.id,
            Subscription.removed_at.is_(None),
        )
        .first()
    )
    if sub is None:
        # The same for an id that does not exist, a removed place and someone else's.
        raise HTTPException(status_code=404, detail="No such subscription.")
    return sub


# ── Unguarded: the pages and signing in ───────────────────────────────────────


@unguarded.get("/account", include_in_schema=False)
def account_page():
    return FileResponse(STATIC_DIR / "account.html", headers=_PAGE_HEADERS)


@unguarded.get("/account/observations", include_in_schema=False)
def observations_page():
    return FileResponse(STATIC_DIR / "observations.html", headers=_PAGE_HEADERS)


def _confirms(key: str) -> Budget:
    """Return the allowance of the member in the *key* of a confirm link."""
    return _confirms_sent.setdefault(
        key.split()[0], Budget(_CONFIRMS_PER_DAY, _CONFIRMS_PER_DAY)
    )


def _may_mail(key: str, code: bool = False, who: str | None = None) -> bool:
    """
    Take one member mail from the limits; False if it may not go.

    *key* names what is limited: an address for a sign-in *code*, a member and
    an address for a confirm link.  *who* asks for a code (visitor()).  429 past the member's own allowance of
    confirm links: "on its way" would be untrue, and it says nothing of others.
    """
    now = time.monotonic()
    if code:
        sent = _code_sent.setdefault(key, Budget(1, _CODES_PER_DAY, _CODES_PER_VISITOR))
        if sent.take(now, who) is not None:
            return False
    elif now - _link_sent.get(key, -_LINK_GAP_S) < _LINK_GAP_S:
        return False
    if not settings.email_enabled:
        # Collect-only would write the link or the code to the log; they must only be mailed.
        log.warning("A member mail was asked for, but SMTP is not configured.")
        return False
    if not code:
        wait = _confirms(key).take(now)
        if wait is not None:
            raise too_many(wait, "email changes")
    if _link_budget.take(who=who) is not None:
        log.warning(
            "Member mail not sent: the cap for the server or one visitor is reached."
        )
        return False
    if not code:
        _link_sent[key] = now
    return True


def _mail(address: str, subject: str, body: str, key: str = "") -> None:
    """Send a member mail.  Not an alert, so it does not go through deliver()."""
    try:
        channels.get_notifier("email").send(address, subject, body)
    except Exception as exc:
        log.error(
            '"%s" to %s was not sent: %s',
            subject,
            channels.mask_recipient(address),
            exc,
        )
        # Let them ask again; the member's allowance for the day and the
        # server-wide cap still bound the retries.
        _link_sent.pop(key, None)
        _code_sent.pop(key, None)


@unguarded.post(
    "/api/member/code",
    response_model=MailedOut,
    status_code=202,
    tags=["member"],
    summary="Mail a sign-in code to an address that gets email alerts or was invited.",
    dependencies=[Depends(_no_store)],
)
def request_code(
    req: EmailIn,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Mail a sign-in code, if the address is an email recipient.

    Nothing is ever mailed to a stranger.  An address that gets no alerts is
    told so (404), or its member would wait for a mail that never comes; that
    is said a few times a day for the server and for a visitor, and past that the answer
    is the member's, so it does not tell a list of addresses apart.  A closed
    account answers like an address that gets none.
    A new code replaces the one before it.
    """
    try:
        address = normalize_address(req.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    member = db.query(Recipient).filter_by(channel="email", address=address).first()
    # A closed account (opennight photos bar) gets no way back in.
    if member is None or member.barred_at is not None:
        if _no_alerts_budget.take(who=visitor(request)) is None:
            raise HTTPException(status_code=404, detail=NO_ALERTS, headers=_NO_STORE)
    elif _may_mail(address, code=True, who=visitor(request)):
        code = "".join(secrets.choice(_CODE_CHARS) for _ in range(6))
        stored = {
            Recipient.signin_code: code,
            Recipient.signin_expires_at: utcnow() + _CODE_TTL,
            Recipient.signin_tries: 0,
        }
        # shortcut: past the cap on "no alerts" this write still makes a member's address answer a little later than an unknown one, at most once a minute; move it after the response if that is ever measured.
        # Not if "Sign out everywhere else" ran meanwhile: it ends waiting codes.
        try:
            written = _write(db, member, stored)
            db.commit()
        except OperationalError:
            # The database was busy and no code was stored: let them ask again.
            _code_sent.pop(address, None)
            raise
        if written:
            background.add_task(
                _mail,
                address,
                messages.SIGN_IN_SUBJECT,
                messages.format_sign_in(
                    f"{code[:3]}-{code[3:]}", _CODE_TTL.seconds // 60
                ),
                address,
            )
    return MailedOut(detail=CODE_ANSWER)


@unguarded.post(
    "/api/member/signin",
    response_model=TokenOut,
    tags=["member"],
    summary="Sign in with the code that was mailed to an address.",
    dependencies=[Depends(_no_store)],
)
def sign_in(req: SignInRequest, request: Request, db: Session = Depends(get_db)):
    """
    Trade a mailed code for the member's sign-in token.

    One refusal for every reason (no such member, no code, an old one, too
    many tries, the wrong code), so it says nothing about who is subscribed.
    429 past one visitor's tries for the day, whatever the address.
    """
    who = visitor(request)
    if who is not None:
        tries = _tried.setdefault(who, Budget(_TRIES_PER_VISITOR, _TRIES_PER_VISITOR))
        wait = tries.take()
        if wait is not None:
            raise too_many(wait, "sign-in tries")
        if len(_tried) > _MAX_TRIERS:
            _tried.pop(next(iter(_tried)), None)
    refused = HTTPException(status_code=403, detail=_BAD_CODE)
    try:
        address = normalize_address(req.email)
    except ValueError:
        raise refused from None
    code = "".join(c for c in req.code.upper() if c in _CODE_CHARS)
    # The try is counted and the code read in one statement, before the code
    # is looked at.  So requests sent together get five tries between them,
    # and a guess is held against the code it was counted on, not against a
    # newer one.
    tried = db.execute(
        update(Recipient)
        .where(
            Recipient.channel == "email",
            Recipient.address == address,
            Recipient.barred_at.is_(None),
            Recipient.signin_expires_at > utcnow(),
            Recipient.signin_tries < _CODE_TRIES,
        )
        .values(signin_tries=Recipient.signin_tries + 1)
        .returning(Recipient.id, Recipient.signin_code, Recipient.manage_token),
        execution_options={"synchronize_session": False},
    ).first()
    db.commit()
    # No stored code is never a match, whatever was typed.
    if (
        tried is None
        or not tried.signin_code
        or not secrets.compare_digest(tried.signin_code, code)
    ):
        raise refused
    # A code works once: for the one request that still finds it, and only
    # while the token is the one it was mailed for ("Sign out everywhere
    # else", an email change and a closed account each replace the token).
    used = (
        db.query(Recipient)
        .filter(
            Recipient.id == tried.id,
            Recipient.manage_token == tried.manage_token,
            Recipient.signin_code == tried.signin_code,
        )
        .update(_NO_CODE)
    )
    db.commit()
    if not used:
        raise refused
    return TokenOut(token=tried.manage_token)


def _move(db: Session, member: Recipient, new: str, undo: dict) -> str:
    """
    Make *new* the member's address everywhere it is stored; the caller commits.

    Every browser's sign-in, a sign-in code and a change that was waiting stop
    with it, and so does the link in alerts sent to the old address, and *undo*
    sets or clears the way back.  Returns the new sign-in token.  404 if the
    link was overtaken by another request, and 409, with nothing changed, if
    another email recipient has the address.
    """
    old, token = member.address, new_token()
    values = {
        Recipient.address: new,
        Recipient.manage_token: token,
        Recipient.unsubscribe_token: None,
    }
    try:
        # UNIQUE (channel, address): refused if someone else gets alerts there.
        moved = _write(db, member, values | _NO_PENDING | _NO_CODE | undo)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="That address already gets alerts from this server, so nothing was changed.",
        ) from None
    if not moved:
        raise HTTPException(status_code=404, detail=_DEAD_LINK)
    # The check cycle and the replies read these strings, not recipient_id.
    db.query(Subscription).filter(
        Subscription.channel == "email", Subscription.recipient == old
    ).update({Subscription.recipient: new})
    db.query(Observation).filter(Observation.recipient == old).update(
        {Observation.recipient: new}
    )
    # Let the address ask for a sign-in code at once.
    _code_sent.pop(new, None)
    return token


@unguarded.post(
    "/api/member/email/confirm",
    response_model=TokenOut,
    tags=["member"],
    summary="Confirm an email change with the token mailed to the new address.",
    dependencies=[Depends(_no_store)],
)
def confirm_email(
    req: ConfirmRequest, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """
    Move a member's alerts to the address that was mailed this token.

    Open, because the new mailbox may be read in a browser that is not signed
    in: holding the token is the proof.  Returns the member's new sign-in
    token, since the one before it stops working.
    """
    member = (
        db.query(Recipient)
        .filter(
            Recipient.pending_token == req.token,
            Recipient.pending_expires_at > utcnow(),
        )
        .first()
    )
    if member is None or member.pending_address is None:
        raise HTTPException(status_code=404, detail=_DEAD_LINK)
    old, new, undo = member.address, member.pending_address, new_token()
    token = _move(
        db,
        member,
        new,
        {
            Recipient.undo_address: old,
            Recipient.undo_token: undo,
            Recipient.undo_expires_at: utcnow() + _UNDO_TTL,
        },
    )
    db.commit()
    if settings.email_enabled:
        link = f"{settings.public_base_url}/account#undo={undo}"
        background.add_task(
            _mail,
            old,
            messages.EMAIL_CHANGED_SUBJECT,
            messages.format_email_changed(channels.mask_recipient(new), link),
        )
    return TokenOut(token=token)


@unguarded.post(
    "/api/member/email/undo",
    response_model=TokenOut,
    tags=["member"],
    summary="Undo an email change with the token mailed to the old address.",
    dependencies=[Depends(_no_store)],
)
def undo_email(
    req: ConfirmRequest, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """
    Move a member's alerts back to the address a change took them from.

    Open for the reason the confirmation is: after the change the old mailbox
    cannot sign in.  Returns the member's new sign-in token; the ones the
    other address was given stop working.
    """
    member = (
        db.query(Recipient)
        .filter(
            Recipient.undo_token == req.token,
            Recipient.undo_expires_at > utcnow(),
        )
        .first()
    )
    if member is None or member.undo_address is None:
        raise HTTPException(status_code=404, detail=_DEAD_LINK)
    left, back = member.address, member.undo_address
    token = _move(db, member, back, _NO_UNDO)
    # Whoever made the change may have turned notifications on for a phone of
    # their own.  The member turns them on again on theirs.
    db.query(PushDevice).filter(PushDevice.recipient_id == member.id).delete()
    db.commit()
    if settings.email_enabled:
        background.add_task(
            _mail,
            left,
            messages.EMAIL_UNDONE_SUBJECT,
            messages.format_email_undone(channels.mask_recipient(back)),
        )
    return TokenOut(token=token)


def _turn_off(db: Session, whose: ColumnElement[bool]) -> None:
    """Turn off, and commit, every place of the recipient that *whose* picks."""
    db.query(Subscription).filter(
        Subscription.recipient_id.in_(select(Recipient.id).where(whose))
    ).update({Subscription.active: False}, synchronize_session=False)
    db.commit()


@unguarded.get("/api/member/unsubscribe/{token}", include_in_schema=False)
def unsubscribe_page(token: str):
    """Show the button.  Changes nothing: mail scanners open links."""
    return RedirectResponse(f"/account#stop={token}", headers=_NO_STORE)


@unguarded.post(
    "/api/member/unsubscribe/{token}",
    status_code=204,
    tags=["member"],
    summary="Stop the alerts with the token from an alert email.",
    dependencies=[Depends(_no_store)],
)
def unsubscribe(token: str, db: Session = Depends(get_db)):
    """
    Turn off every place of the recipient whose alert carried this token.

    Open, because a mail program's own button sends it (RFC 8058, with a form
    body that is not read).  The answer is the same for a token nobody has.
    It has no limit that a flood of made-up tokens could spend for everyone:
    such a token costs one indexed read and writes nothing.
    """
    who = db.query(Recipient.id).filter(Recipient.unsubscribe_token == token).scalar()
    if who is not None:
        _turn_off(db, Recipient.id == who)
        # The only record of why this member's alerts stopped.
        log.info("Recipient %s stopped their alerts with the link in an email.", who)


def _notified_alert(db: Session, key: str) -> AlertLog | None:
    """
    Return the alert whose notification carried *key*, while an answer still counts.

    As long as a "Y" or "N" to the alert would (observations._REPLY_WINDOW),
    and not for a closed account.
    """
    return (
        db.query(AlertLog)
        .join(Subscription, AlertLog.subscription_id == Subscription.id)
        .join(Recipient, Subscription.recipient_id == Recipient.id)
        .filter(
            AlertLog.push_key == key,
            AlertLog.alerted.is_(True),
            AlertLog.checked_at >= utcnow() - observations._REPLY_WINDOW,
            Recipient.barred_at.is_(None),
        )
        .first()
    )


@unguarded.post(
    "/api/member/push/shown",
    status_code=204,
    tags=["member"],
    summary="A phone says it showed the notification with this key.",
    dependencies=[Depends(_no_store)],
)
def push_shown(req: PushShownIn, request: Request, db: Session = Depends(get_db)):
    """
    Mark the alert's notification as shown, for the admin page.

    Open, because the page's service worker sends it and cannot read the
    sign-in.  The key came in the notification itself and marks only that
    one; the answer is the same for a key nobody has.
    """
    wait = _shown_budget.take(who=visitor(request))
    if wait is not None:
        raise too_many(wait, "notifications")
    alert = db.query(AlertLog).filter(AlertLog.push_key == req.key).first()
    # A key nobody has costs one indexed read and writes nothing.
    if alert is not None and alert.push_shown_at is None:
        alert.push_shown_at = utcnow()
        db.commit()


@unguarded.post(
    "/api/member/push/answer",
    status_code=204,
    tags=["member"],
    summary="Saw the aurora or not, answered from the notification with this key.",
    dependencies=[Depends(_no_store)],
)
def push_answer(req: PushAnswerIn, request: Request, db: Session = Depends(get_db)):
    """
    Store the answer as a "Y" or "N" to that alert is stored.

    Open, as a reply by text is: the key came in the notification, answers
    that one alert and nothing else, and stops working when a reply would.
    The answer is the same for a key nobody has and for one too old.
    """
    wait = _answer_budget.take(who=visitor(request))
    if wait is not None:
        raise too_many(wait, "answers")
    alert = _notified_alert(db, req.key)
    if alert is not None and alert.subscription is not None:
        observations.record_observation(
            db,
            saw_aurora=req.saw_aurora,
            recipient=alert.subscription.recipient,
            source="push_reply",
            link="reply",
            alert=alert,
        )


# ── Signed in ─────────────────────────────────────────────────────────────────


@router.get(
    "/me",
    response_model=MemberOut,
    summary="My address and my subscriptions.",
)
def me(member: Recipient = Depends(require_member), db: Session = Depends(get_db)):
    return _member_out(db, member)


@router.patch(
    "/subscriptions/{subscription_id}",
    response_model=SubscriptionOut,
    summary="Change one of my subscriptions: threshold, drive limit, sightings nearby, channels, on or off.",
)
def update_subscription(
    subscription_id: RowId,
    patch: SubscriptionPatch,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    sub = _own_subscription(db, member, subscription_id)
    changes = patch.model_dump(exclude_unset=True)
    low = changes.get("threshold", MIN_THRESHOLD) < MIN_THRESHOLD
    if low and not admin.is_admin_member(member):
        raise HTTPException(
            status_code=422, detail=f'The lowest "Alert at" is {MIN_THRESHOLD:g}.'
        )
    for name, value in changes.items():
        setattr(sub, name, value)
    if (
        patch.model_fields_set & {"notify", "email"}
        and sub.notify is False
        and sub.email is False
    ):
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail="A place needs one channel. To stop its alerts, switch the place off.",
        )
    db.commit()
    return _subscription_out(db, sub)


@router.post(
    "/subscriptions",
    response_model=MemberOut,
    status_code=201,
    summary="Add a place to get alerts for.",
)
def add_place(
    req: PlaceIn,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    name = req.place.strip()
    # Before any write: no write lock is held during a slow lookup.
    lat, lon = _locate(name, req.spot)
    # An email change may have finished during the lookup.  It replaces the
    # token with the address, so this refuses a place under the old address.
    if not _write(db, member, {Recipient.manage_token: member.manage_token}):
        raise _signed_out()
    mine = db.query(Subscription).filter(Subscription.recipient_id == member.id)
    same = (
        mine.filter(Subscription.lat == lat, Subscription.lon == lon)
        # One still on the page before one that was removed.
        .order_by(Subscription.removed_at.is_not(None), Subscription.id)
        .first()
    )
    refused = None
    if same is not None and same.removed_at is None:
        refused = "That place is already on your page."
    elif mine.filter(Subscription.removed_at.is_(None)).count() >= _MAX_PLACES:
        refused = f"A page holds {_MAX_PLACES} places. Remove one to add another."
    if refused:
        db.rollback()
        raise HTTPException(status_code=409, detail=refused)
    if same is not None:
        # Removed before: the same row comes back, with its settings and history.
        # shortcut: places removed and never added again are not counted, so a
        # member can leave many rows; cap them when strangers can sign up.
        same.removed_at, same.active, same.address = None, req.active, name
        same.nickname = req.nickname or same.nickname
    else:
        db.add(
            Subscription(
                channel=member.channel,
                recipient=member.address,
                recipient_id=member.id,
                address=name,
                nickname=req.nickname,
                active=req.active,
                lat=lat,
                lon=lon,
            )
        )
    db.commit()
    return _member_out(db, member)


@router.delete(
    "/subscriptions/{subscription_id}",
    response_model=MemberOut,
    summary="Take a place off my page and stop its alerts.",
)
def remove_place(
    subscription_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    sub = _own_subscription(db, member, subscription_id)
    # Not deleted: the sky logged there and my reports from it keep their place.
    sub.removed_at, sub.active = utcnow(), False
    db.commit()
    return _member_out(db, member)


@router.post(
    "/pause", response_model=MemberOut, summary="Turn all my subscriptions off."
)
def pause(member: Recipient = Depends(require_member), db: Session = Depends(get_db)):
    _turn_off(db, Recipient.id == member.id)
    return _member_out(db, member)


@router.get(
    "/observations",
    response_model=list[ObservationOut],
    summary="All my reports and replies that the fit can use, newest first.",
)
def all_observations(
    member: Recipient = Depends(require_member), db: Session = Depends(get_db)
):
    # shortcut: no paging, the newest 1000; page it when a member has more.
    return _observations_out(db, member)


# ── A photo of the night ──────────────────────────────────────────────────────


def _photo_dir() -> Path:
    if not settings.photo_dir:
        raise HTTPException(status_code=404, detail="This server keeps no photos.")
    folder = Path(settings.photo_dir)
    # Never created here: on a drive that is not mounted it is missing.
    if not folder.is_dir():
        log.warning("PHOTO_DIR %s is not a folder: photos are refused.", folder)
        raise _photos_away()
    return folder


def _photos_away() -> HTTPException:
    return HTTPException(status_code=503, detail="Photos are not available right now.")


def _elsewhere(obs: Observation) -> bool:
    return obs.subscription_id is None and obs.lat is not None


def _my_observation(db: Session, member: Recipient, observation_id: int) -> Observation:
    obs = (
        db.query(Observation)
        .filter(
            Observation.id == observation_id,
            Observation.recipient == member.address,
        )
        .first()
    )
    if obs is None:
        raise HTTPException(status_code=404, detail="No such report.")
    return obs


@router.put(
    "/observations/{observation_id}",
    status_code=204,
    summary="Correct one of my reports.",
)
def correct_observation(
    observation_id: RowId,
    req: EditIn,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Replace the answer and the note, and the time and the place when given.

    Those two chose the sky the report is linked to, so only a report from
    somewhere else takes them: it waits for its conditions again, as a new one.
    """
    obs = _my_observation(db, member, observation_id)
    if req.observed_at is not None or req.location is not None:
        _move_report(db, member, obs, req)
    obs.saw_aurora, obs.intensity = req.saw_aurora, req.intensity
    obs.clouds, obs.note = req.clouds, req.note or None
    db.commit()
    # Read again after the commit: the photo may have been shared meanwhile.
    if obs.photo_public_at is not None:
        photos.refresh()  # it says what was seen, when and about where


def _move_report(db: Session, member: Recipient, obs: Observation, req: EditIn) -> None:
    """Give a report from somewhere else another time or place; the caller commits."""
    if not _elsewhere(obs) or obs.lat is None or obs.lon is None:
        raise HTTPException(
            status_code=422,
            detail="Only a report from somewhere else can get another time or place. "
            "Delete this one and report the night again.",
        )
    # As a new report, with what is not given as it was.
    here = Spot(lat=obs.lat, lon=obs.lon)
    _, lat, lon, when, *_rest = _place_and_time(
        db,
        member,
        ObservationIn(
            location=req.location or f"{obs.lat},{obs.lon}",
            spot=req.spot if req.location else here,
            observed_at=req.observed_at or obs.observed_at.replace(tzinfo=dt.UTC),
            saw_aurora=req.saw_aurora,
        ),
    )
    same_sky = observations.same_hour(db, member.address, lat, lon, when)
    if same_sky.filter(Observation.id != obs.id).first():
        raise HTTPException(
            status_code=409,
            detail="You already have a report for that place and hour. "
            "Edit or delete that one.",
        )
    # An email change during the lookup moved my reports to the new address:
    # the check above then looked under the old one and found none.
    if not _write(db, member, {Recipient.manage_token: member.manage_token}):
        raise _signed_out()
    if same_sky.filter(Observation.id == obs.id).first() is None:
        obs.alert_log_id = None  # backfill.link_pending looks the new sky up
        # Written even if it was None when read: link_pending may have linked the
        # old sky while the place was searched for.
        flag_modified(obs, "alert_log_id")
    obs.lat, obs.lon, obs.observed_at = lat, lon, when
    obs.place = req.location or obs.place


@router.delete(
    "/observations/{observation_id}",
    status_code=204,
    summary="Delete one of my reports, and its photo.",
)
def delete_observation(
    observation_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    with photos.lock:
        obs = _my_observation(db, member, observation_id)
        if obs.photo:
            if not settings.photo_dir:
                raise _photos_away()  # its file could not be deleted
            _remove_photo(db, obs, _photo_dir())
        db.delete(obs)
        db.commit()


async def _photo_body(
    request: Request,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
) -> bytes:
    """Read at most a photo's worth of the body, and only for a signed-in member."""
    # The token check left the session holding a pooled connection: give it
    # back, or a few slow uploads would keep the check cycle waiting for one.
    db.rollback()
    data = bytearray()
    try:
        async with asyncio.timeout(_PHOTO_SECONDS):
            async for chunk in request.stream():
                data += chunk
                if len(data) > _PHOTO_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"A photo is at most {_PHOTO_BYTES // 1_000_000} MB.",
                    )
    except TimeoutError:
        raise HTTPException(
            status_code=408, detail="The photo took too long to arrive."
        ) from None
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="The upload stopped.") from None
    return bytes(data)


@router.put(
    "/observations/{observation_id}/photo",
    status_code=204,
    summary="Attach my photo of that night to my report (a JPEG, replacing the one there).",
)
def put_photo(
    observation_id: RowId,
    data: bytes = Depends(_photo_body),
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Keep the photo as two files in ``PHOTO_DIR`` and their name on the report.

    The server draws the picture again (`photos.clean`), so the files hold
    nothing the camera wrote into the upload.  A new photo is private, even
    where the one it replaces was shared.
    """
    folder = _photo_dir()
    with photos.lock:
        obs = _my_observation(db, member, observation_id)
        others = (
            db.query(Observation)
            .filter(
                Observation.recipient == member.address,
                Observation.photo.is_not(None),
                Observation.id != obs.id,
            )
            .count()
        )
        if others >= _PHOTOS_PER_MEMBER:
            raise HTTPException(
                status_code=422,
                detail=f"You have {_PHOTOS_PER_MEMBER} photos. Remove one first.",
            )
        try:
            name = photos.store(folder, data)
        except ValueError:
            raise HTTPException(
                status_code=422, detail="That file could not be read as a JPEG picture."
            ) from None
        except OSError as exc:
            log.warning("Could not write a photo to %s: %s", folder, exc)
            raise _photos_away() from None
        old, was_public = obs.photo, obs.photo_public_at is not None
        obs.photo, obs.photo_public_at = name, None
        try:
            if was_public:
                photos.unlist(db, folder)
            else:
                db.commit()
        except Exception as exc:
            db.rollback()
            try:
                photos.remove(folder, name)
            except OSError as left:
                log.warning("Photo %s was not saved, nor deleted: %s", name, left)
            if was_public:
                # The old photo is still shared: the list may have dropped it.
                with contextlib.suppress(OSError):
                    photos.write_public(db, folder)
            if isinstance(exc, OSError):
                log.warning("Could not write the list of shared photos: %s", exc)
                raise _photos_away() from None
            raise
        if old:
            try:
                photos.remove(folder, old)
            except OSError as exc:
                # The new photo is in place and the old one is off the list.
                log.warning("Photo %s was replaced but not deleted: %s", old, exc)


@router.get("/observations/{observation_id}/photo", summary="My photo of that night.")
def get_photo(
    observation_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    folder = _photo_dir()
    obs = _my_observation(db, member, observation_id)
    try:
        # "": a report with no photo names a file that is not there.
        data = photos.paths(folder, obs.photo or "")[0].read_bytes()
    except OSError:
        raise HTTPException(status_code=404, detail="No photo.") from None
    # A Response returned as it is does not get the router's headers.
    return Response(data, media_type="image/jpeg", headers=_NO_STORE)


def _remove_photo(db: Session, obs: Observation, folder: Path) -> None:
    """Take *obs*'s photo off the list and the drive, or raise a 503; the caller commits."""
    old, was_public = obs.photo, obs.photo_public_at is not None
    obs.photo = obs.photo_public_at = None
    db.flush()
    try:
        # The row last: while it names the photo, its member can try again.
        if was_public:
            photos.write_public(db, folder)
        if old:
            photos.remove(folder, old)
    except OSError as exc:
        db.rollback()
        log.warning("Could not remove a photo from %s: %s", folder, exc)
        if was_public:
            # The report still says public, so the list must too, now and
            # not whenever it is next written.
            with contextlib.suppress(OSError):
                photos.write_public(db, folder)
        raise _photos_away() from None


@router.delete(
    "/observations/{observation_id}/photo",
    status_code=204,
    summary="Remove my photo from my report.",
)
def delete_photo(
    observation_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    # 503 with the folder away: "removed" must mean the file is gone.
    folder = _photo_dir()
    with photos.lock:
        obs = _my_observation(db, member, observation_id)
        _remove_photo(db, obs, folder)
        db.commit()


class ShareIn(BaseModel):
    agree: bool
    """To the photo rules, which the page shows beside the box."""


@router.put(
    "/observations/{observation_id}/photo/public",
    status_code=204,
    summary="Show my photo of that night to everyone, on the public map and in the gallery.",
)
def share_photo(
    observation_id: RowId,
    req: ShareIn,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Put the photo on the public list, with its place blurred to about 50 km.

    Nothing is copied.  The member agrees to the photo rules with every
    share; the first time is kept (``Recipient.photo_terms_at``).
    """
    folder = _photo_dir()
    if not req.agree:
        raise HTTPException(
            status_code=422, detail="Agree to the photo rules to share a photo."
        )
    with photos.lock:
        obs = _my_observation(db, member, observation_id)
        home = db.get(Subscription, obs.subscription_id or 0)
        if obs.photo is None or None in photos.place_of(obs, home):
            raise HTTPException(status_code=404, detail="No photo with a place.")
        # Before anything is committed (see _write).
        if member.photo_terms_at is None and not _write(
            db, member, {Recipient.photo_terms_at: utcnow()}
        ):
            raise _signed_out()
        _share(db, obs, folder, True)


def _share(db: Session, obs: Observation, folder: Path, public: bool) -> None:
    before = obs.photo_public_at
    try:
        photos.share(db, obs, folder, public)
    except OSError as exc:
        # The list could not be written, so the row goes back to what the list
        # says.  A share is committed by now: left there, the photo would go
        # public with the next list, after its member was told it did not.
        db.rollback()
        obs.photo_public_at = before
        db.commit()
        log.warning("Could not write the list of shared photos: %s", exc)
        raise _photos_away() from None


@router.delete(
    "/observations/{observation_id}/photo/public",
    status_code=204,
    summary="Stop showing my photo to everyone.",
)
def unshare_photo(
    observation_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    folder = _photo_dir()
    with photos.lock:
        _share(db, _my_observation(db, member, observation_id), folder, False)


def _refuse_unusable(
    req: ObservationIn, at: dt.datetime, margin: dt.timedelta = dt.timedelta(0)
) -> None:
    """Raise a 422 when *at* is more than *margin* outside the times a report may have."""
    # Before converting it: a time at the edge of the calendar cannot be made UTC.
    age = utcnow().replace(tzinfo=dt.UTC) - at
    if age < -_CLOCK_SLACK - margin:
        raise HTTPException(
            status_code=422,
            detail="That time is in the future. Check the date and the time.",
        )
    # An alert's site has its own, narrower rule (_ALERT_NIGHT).
    if req.alert_id is None and at < ARCHIVE_START - margin:
        raise HTTPException(
            status_code=422,
            detail="Reports are taken from January 1, 1940 (UTC) on, where the "
            "weather archive starts.",
        )


def _place_and_time(
    db: Session, member: Recipient, req: ObservationIn
) -> tuple[str, float, float, dt.datetime, Subscription | None, AlertLog | None]:
    """Find where and when (UTC, naive) a report is about; 4xx when the fit could not use it."""
    observed_at = req.observed_at
    local = observed_at.tzinfo is None
    if local:
        # No zone is a day from UTC: a hopeless time is refused before it costs
        # a place search.
        _refuse_unusable(req, observed_at.replace(tzinfo=dt.UTC), dt.timedelta(days=1))
    else:
        _refuse_unusable(req, observed_at)
    sub = alert = None
    if req.subscription_id is not None:
        sub = _own_subscription(db, member, req.subscription_id)
        name, lat, lon = sub.address, sub.lat, sub.lon
    elif req.alert_id is not None:
        found = _site_alerts(db, member).filter(AlertLog.id == req.alert_id).first()
        if found is None:
            # The same for one that does not exist, is too old or is someone else's.
            raise HTTPException(status_code=404, detail="No such alert.")
        alert, site = found
        name, lat, lon = _site_name(site), site.lat, site.lon
    else:
        name = req.location or ""  # the validator left exactly one of the two
        lat, lon = _locate(name, req.spot)
    sent = alert and alert.checked_at.replace(tzinfo=dt.UTC)
    if local:
        zone = messages.site_timezone(lat, lon) or "UTC"
        observed_at = observed_at.replace(tzinfo=ZoneInfo(zone))
        # The hour that comes twice in autumn: the first, unless the alert came later.
        if sent and observed_at < sent:
            observed_at = observed_at.replace(fold=1)
        _refuse_unusable(req, observed_at)
    # The label goes on the sky logged when the alert was sent.
    if sent and not -_CLOCK_SLACK <= observed_at - sent <= _ALERT_NIGHT:
        raise HTTPException(
            status_code=422,
            detail=f"Give a time in the 12 hours after the alert for {name}.",
        )
    when = observed_at.astimezone(dt.UTC).replace(tzinfo=None)
    # The fit has no feature for daylight, so a "saw nothing" at noon would
    # teach it that those conditions hide the aurora.  Also catches am for pm.
    if _darkness(lat, lon, observed_at) == 0:
        raise HTTPException(
            status_code=422,
            detail=f"The sun was up at {name} then. Check the date and the time.",
        )
    return name, lat, lon, when, sub, alert


def _goes_on_the_log(
    db: Session, member: Recipient, sub: Subscription, when: dt.datetime
) -> bool:
    """Whether a report at a member's own place labels what was logged there."""
    snapshot = observations.nearest_snapshot(db, [sub.id], when)
    if snapshot is None:
        return False
    # A second report replaces the first, wherever that one went.
    mine = db.query(Observation).filter(Observation.recipient == member.address)
    if mine.filter(Observation.alert_log_id == snapshot.id).first():
        return True
    if observations.same_hour(db, member.address, sub.lat, sub.lon, when).first():
        return False
    # The fit must not get the log's old rows: some hold other inputs than
    # the score uses now (docs/roadmap.md).
    return utcnow() - when <= _REPORT_WINDOW


@router.post(
    "/observations",
    status_code=201,
    response_class=Response,  # no body: the Location header names the report
    summary="Report whether I saw the aurora, at one of my places or elsewhere.",
)
def report_observation(
    req: ObservationIn,
    response: Response,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Store what the member saw as a label for the conditions of that time.

    At one of their own places the label goes on the snapshot logged for it
    nearest in time, and replaces the member's earlier one on it.  At the site
    an alert sent them to it goes on that alert's snapshot, as a Y/N reply
    would.  Anywhere else nothing was logged, nor at a place of theirs whose
    alerts were off then, and a night there more than 7 days ago is not put on
    the log either: the report is stored with its coordinates and
    ``backfill.link_pending`` reconstructs the conditions later.
    Wherever it is, a report that would replace one with a photo is refused
    (409): that one is corrected with "Edit" instead.

    Nothing is stored for a time the fit could not use: in the future, before
    the weather archive starts, or in daylight.  At an alert's site it must
    also be in the 12 hours after the alert.

    The answer has no body: ``Location`` names the stored report, for its photo.
    """
    name, lat, lon, when, sub, alert = _place_and_time(db, member, req)
    if sub is not None and not _goes_on_the_log(db, member, sub, when):
        sub = None  # as a typed place: its sky is looked up in the archives
    # An email change may have finished while the place was looked up.  It
    # replaces the token with the address, so this refuses a report under the
    # old address, which the member's own list would not show.
    if not _write(db, member, {Recipient.manage_token: member.manage_token}):
        raise _signed_out()
    answer = {
        "saw_aurora": req.saw_aurora,
        "observed_at": when,
        "recipient": member.address,
        "intensity": req.intensity,
        "clouds": req.clouds,
        "note": req.note or None,
        "source": "member_page",
        "new": True,
    }
    try:
        if alert is not None:
            obs = observations.record_observation(db, alert=alert, **answer)
        elif sub is not None:
            obs = observations.record_observation(
                db, subscription_id=sub.id, link="nearest", **answer
            )
        else:
            obs = observations.record_observation(
                db, lat=lat, lon=lon, place=name, link="later", **answer
            )
    except observations.HasPhoto:
        db.rollback()
        # Storing it would put that photo on this answer, and a photo sent
        # with this one would delete it.
        raise HTTPException(
            status_code=409,
            detail="Not saved: you already have a report with a photo for that "
            'place and time. Open it under "Table" and choose "Edit" to change '
            "what you saw.",
        ) from None
    response.headers["Location"] = f"/api/member/observations/{obs.id}"


# ── Notifications from the site ───────────────────────────────────────────────


def _device_label(user_agent: str) -> str:
    """'Chrome on Android' from a User-Agent: enough to tell a member's devices apart."""
    # In this order: Edge also says Chrome, and every one of them says Safari.
    browser = next(
        (
            name
            for mark, name in (
                ("Edg", "Edge"),
                ("Firefox", "Firefox"),
                ("FxiOS", "Firefox"),
                ("Chrome", "Chrome"),
                ("CriOS", "Chrome"),
                ("Safari", "Safari"),
            )
            if mark in user_agent
        ),
        "Browser",
    )
    system = next(
        (
            name
            for mark, name in (
                ("Android", "Android"),
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Windows", "Windows"),
                ("Mac OS X", "Mac"),
                ("Linux", "Linux"),
            )
            if mark in user_agent
        ),
        None,
    )
    return f"{browser} on {system}" if system else browser


def _devices_out(db: Session, member: Recipient, this: int | None = None) -> DevicesOut:
    mine = db.query(PushDevice).filter(PushDevice.recipient_id == member.id)
    return DevicesOut(
        devices=[
            DeviceOut(
                id=d.id,
                label=d.label,
                created_at=d.created_at.replace(tzinfo=dt.UTC),
                last_sent_at=d.last_sent_at and d.last_sent_at.replace(tzinfo=dt.UTC),
                gone=d.gone_at is not None,
            )
            for d in mine.order_by(PushDevice.id)
        ],
        this=this,
    )


def _push_notifier() -> channels.PushNotifier:
    """Return the notifier, or refuse when this server has no keys to sign with."""
    notifier = channels.get_notifier(channels.PushNotifier.channel)
    if not notifier.enabled:
        raise HTTPException(
            status_code=409, detail="This server does not send notifications."
        )
    return cast(channels.PushNotifier, notifier)


@router.get(
    "/push",
    response_model=DevicesOut,
    summary="The phones and browsers my notifications go to.",
)
def devices(member: Recipient = Depends(require_member), db: Session = Depends(get_db)):
    return _devices_out(db, member)


@router.post(
    "/push",
    response_model=DevicesOut,
    summary="Show my alerts on this phone or browser.",
)
def add_device(
    req: DeviceIn,
    request: Request,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Keep the address the browser's push service gave the page.

    Sent only after a tap on "Turn on for this device": a device that was
    removed comes back no other way.  The same address is one device, whoever
    was signed in on that browser before.  The member's first device adds
    "App" to the place it was added from, or to all of them without one; a
    later one leaves the other places as they are.
    """
    _push_notifier()
    chosen = req.subscription_id and _own_subscription(db, member, req.subscription_id)
    first = _live_devices(db, member).first() is None
    if not is_push_service(req.endpoint):
        # This server will POST to it: only a browser's push service will do.
        raise HTTPException(
            status_code=422,
            detail="This browser's notification service is not one this server "
            "sends to. Chrome, Edge, Firefox and Safari work.",
        )
    if not are_device_keys(req.keys.p256dh, req.keys.auth):
        raise HTTPException(
            status_code=422,
            detail="This browser sent keys this server cannot send with. "
            "Turn notifications off for this site in the browser, then on again here.",
        )
    device = db.query(PushDevice).filter(PushDevice.endpoint == req.endpoint).first()
    if device is None:
        mine = db.query(PushDevice).filter(PushDevice.recipient_id == member.id)
        if mine.count() >= _MAX_DEVICES:
            raise HTTPException(
                status_code=409,
                detail=f"A page holds {_MAX_DEVICES} devices. Remove one to add another.",
            )
        device = PushDevice(endpoint=req.endpoint)
        db.add(device)
    device.recipient_id, device.gone_at = member.id, None
    device.p256dh, device.auth = req.keys.p256dh, req.keys.auth
    device.label = _device_label(request.headers.get("user-agent", ""))
    try:
        if first:
            # Until now every alert went by email, whatever the two switches said.
            db.query(Subscription).filter(
                Subscription.recipient_id == member.id,
                Subscription.removed_at.is_(None),
            ).update({Subscription.notify: not chosen, Subscription.email: True})
        if chosen:
            chosen.notify = True
        db.commit()
    except IntegrityError:
        # Two tabs of one browser registered the same address at once.
        db.rollback()
        raise HTTPException(
            status_code=409, detail="This device was just added. Reload the page."
        ) from None
    return _devices_out(db, member, device.id)


@router.post(
    "/push/this",
    response_model=DevicesOut,
    summary="My devices, and which of them this browser is.",
)
def this_device(
    req: EndpointIn,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Return the list, with ``this`` set when the browser's address is on it.

    What the page asks at each visit of a browser that has notifications on.
    It writes nothing: a device that was removed from another browser stays
    removed.  The address comes in the body, which no log keeps.
    """
    device = (
        db.query(PushDevice.id)
        .filter(
            PushDevice.endpoint == req.endpoint, PushDevice.recipient_id == member.id
        )
        .first()
    )
    return _devices_out(db, member, device.id if device else None)


@router.delete(
    "/push/{device_id}",
    response_model=DevicesOut,
    summary="Stop showing my alerts on one device.",
)
def remove_device(
    device_id: RowId,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    # The same for an id that does not exist and someone else's.
    removed = (
        db.query(PushDevice)
        .filter(PushDevice.id == device_id, PushDevice.recipient_id == member.id)
        .delete()
    )
    if not removed:
        raise HTTPException(status_code=404, detail="No such device.")
    db.commit()
    return _devices_out(db, member)


@router.post(
    "/push/test",
    response_model=MailedOut,
    summary="Send a test notification to my devices.",
)
def send_test(
    member: Recipient = Depends(require_member), db: Session = Depends(get_db)
):
    """Not an alert: it starts no cooldown, logs no snapshot and asks nothing."""
    notifier = _push_notifier()
    wait = _push_test_budget.take()
    if wait is not None:
        raise too_many(wait, "test notifications")
    address = member.address
    # Nothing was written, and the read ends here: the send takes its own session.
    db.rollback()
    try:
        # Not an alert, so it does not go through deliver(), like the member mails.
        took = notifier.push(
            address,
            {"title": messages.TEST_SUBJECT, "body": messages.PUSH_TEST_MESSAGE},
        )
    except Exception as exc:
        log.warning(
            "A test notification for %s was not sent: %s",
            channels.mask_recipient(address),
            str(exc).replace(address, channels.mask_recipient(address)),
        )
        raise HTTPException(
            status_code=502,
            detail="No device took the test. Turn notifications on again on the "
            "phone, then try once more.",
        ) from exc
    return MailedOut(
        detail=f"Sent to {took} device{'' if took == 1 else 's'}. "
        "It should show within a minute."
    )


@router.post(
    "/email/test",
    response_model=MailedOut,
    summary="Mail a test to my address.",
)
def send_email_test(
    member: Recipient = Depends(require_member), db: Session = Depends(get_db)
):
    """Not an alert, as ``send_test``: it says at once whether the mail server took it."""
    if member.channel != "email" or not settings.email_enabled:
        raise HTTPException(status_code=409, detail="This server sends you no email.")
    wait = _email_test_budget.take(who=str(member.id))
    if wait is not None:
        raise too_many(wait, "test emails")
    address = member.address
    db.rollback()  # the read ends here: a mail server can take seconds
    try:
        channels.get_notifier("email").send(
            address, messages.TEST_SUBJECT, messages.EMAIL_TEST_MESSAGE
        )
    except Exception as exc:
        masked = channels.mask_recipient(address)
        log.error(
            "A test email to %s was not sent: %s",
            masked,
            str(exc).replace(address, masked),
        )
        raise HTTPException(
            status_code=502,
            detail="The mail server did not take the test, so alerts by email may "
            "not reach you either. Tell the person who runs this server.",
        ) from exc
    return MailedOut(
        detail=f"Sent to {address}. If it is not there in a few minutes, look in "
        "the spam folder."
    )


@router.post(
    "/token",
    response_model=TokenOut,
    summary="Replace my sign-in token. Every other browser is signed out.",
)
def replace_token(
    member: Recipient = Depends(require_member), db: Session = Depends(get_db)
):
    token = new_token()
    # Whoever had the old token may have asked for an email change or a
    # sign-in code with it.  The undo of a confirmed change stays: it belongs
    # to the old mailbox.
    values = {Recipient.manage_token: token} | _NO_PENDING | _NO_CODE
    if not _write(db, member, values):
        raise _signed_out()
    db.commit()
    # A browser that was just signed out may ask for a code at once.
    _code_sent.pop(member.address, None)
    return TokenOut(token=token)


@router.post(
    "/email",
    response_model=MailedOut,
    status_code=202,
    summary="Mail a confirm link to a new address. Nothing changes until it is confirmed.",
)
def request_email_change(
    req: EmailIn,
    background: BackgroundTasks,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    """
    Start an email change: the new address gets a link and has to agree.

    Whether the address already belongs to another member is not looked at
    here, so the answer cannot say; that change is refused at the confirm.
    """
    if member.channel != "email":
        raise HTTPException(
            status_code=409, detail="Only an email address can be changed here."
        )
    try:
        address = normalize_address(req.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if address == member.address:
        raise HTTPException(status_code=422, detail="That is already your address.")
    if member.undo_expires_at and member.undo_expires_at > utcnow():
        raise HTTPException(
            status_code=409,
            detail="Your address was changed in the last 7 days. It can be changed "
            "again after that; until then the old address can undo the change.",
        )
    # The hour is this member's own, apart from the limit on the address's
    # sign-in codes: sharing one would show whether the address is a member's,
    # and let one member hold up another's sign-in.  A space is in no address.
    key = f"{member.id} {address}"
    # The hour protects a mailed link that still works.  One that was cancelled,
    # replaced, used or is too old must not hold up the next.
    if (
        member.pending_address != address
        or member.pending_expires_at is None
        or member.pending_expires_at <= utcnow()
    ):
        _link_sent.pop(key, None)
    # Only when the mail goes out: a second request within the hour must not
    # replace the token in the mail that was sent.
    if _may_mail(key):
        token = new_token()
        pending = {
            Recipient.pending_address: address,
            Recipient.pending_token: token,
            Recipient.pending_expires_at: utcnow() + _CONFIRM_TTL,
        }
        if not _write(db, member, pending):
            _link_sent.pop(key, None)
            raise _signed_out()
        db.commit()
        link = f"{settings.public_base_url}/account#confirm={token}"
        background.add_task(
            _mail,
            address,
            messages.EMAIL_CONFIRM_SUBJECT,
            messages.format_email_confirm(link),
            key,
        )
    return MailedOut(detail=EMAIL_ANSWER)
