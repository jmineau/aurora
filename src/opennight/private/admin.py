"""
Admin page for whoever hosts this instance.

    GET  /admin                 the page (static HTML)
    GET  /api/admin/overview    health, channels, subscriptions, pairings, alert log
    GET  /api/admin/calibration the labels so far, and what a fit to them would change
    POST /api/admin/people      invite an address: they add their own places at /account

**Off by default.**  With ``ADMIN_PASSWORD`` and ``ADMIN_EMAIL`` unset every
route here answers 404, so an instance that never configured it exposes
nothing.  There are two ways in:

- ``ADMIN_PASSWORD``: HTTP Basic credentials (user ``admin``, that password);
  the browser asks once and then sends them with the page's own fetches.
- ``ADMIN_EMAIL`` with the member page on: the sign-in token of the member
  with that address, sent by the page in ``X-Member-Token``.  The page itself
  (the ``page`` router) is then served to anyone, since a link cannot carry a
  header and the page holds no data.

Why Basic auth is in docs/service-design.md.  A route that changes something
takes the admin's sign-in only (``require_admin_member``), never the password:
a browser sends Basic credentials with a request another site starts, but no
site can make it send that header.

The page shows subscribers' email addresses and phone numbers in full: only the
host can open it.  inReach reply tokens and conversation ids are never sent in
full: they are capabilities (anyone holding one can message the device).
"""

from __future__ import annotations

import datetime as dt
import logging
import secrets

import numpy as np
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from opennight import channels, messages
from opennight.config import settings
from opennight.db import (
    AlertLog,
    InReachConversation,
    Observation,
    Recipient,
    Subscription,
    get_db,
    recipient_for,
    utcnow,
)
from opennight.public.common import (
    CONTENT_SECURITY_POLICY,
    STATIC_DIR,
    Budget,
    CalibrationOut,
    calibration_out,
    too_many,
)

log = logging.getLogger(__name__)

basic = HTTPBasic(auto_error=False, realm="OpenNight admin")
_NO_STORE = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
_PAGE_HEADERS = _NO_STORE | {"Content-Security-Policy": CONTENT_SECURITY_POLICY}


def is_admin(credentials: HTTPBasicCredentials | None) -> bool:
    """Return True for valid admin credentials (user ``admin``, ADMIN_PASSWORD)."""
    return bool(
        settings.admin_enabled
        and credentials is not None
        # Compare both, always, in constant time: no early exit on the username.
        and secrets.compare_digest(credentials.username.encode(), b"admin")
        & secrets.compare_digest(
            credentials.password.encode(), settings.admin_password.encode()
        )
    )


def _require_credentials(credentials: HTTPBasicCredentials | None) -> None:
    if not is_admin(credentials):
        raise HTTPException(
            status_code=401,
            detail="Admin credentials required.",
            headers={
                "WWW-Authenticate": 'Basic realm="OpenNight admin", charset="UTF-8"'
            },
        )


def is_admin_member(member: Recipient | None) -> bool:
    """Return True when this member is the one ADMIN_EMAIL names."""
    return bool(
        settings.admin_member_enabled
        and member is not None
        and member.channel == channels.EmailNotifier.channel
        and member.address == settings.admin_email
    )


def _is_admin_token(db: Session, member_token: str | None) -> bool:
    return bool(
        settings.admin_member_enabled
        and member_token
        and is_admin_member(
            # A closed account (opennight photos bar) opens nothing, as on the member page.
            db.query(Recipient)
            .filter(
                Recipient.manage_token == member_token, Recipient.barred_at.is_(None)
            )
            .first()
        )
    )


def require_admin_member(
    member_token: str | None = Header(default=None, alias="X-Member-Token"),
    db: Session = Depends(get_db),
) -> None:
    """
    For a route that changes something: the admin's sign-in, not the password.

    A browser sends Basic credentials with a request that another site
    starts, so the password alone would let a page elsewhere press the button.
    No site can make a browser send this header, so there is no CSRF check.
    """
    if not _is_admin_token(db, member_token):
        raise HTTPException(
            status_code=403,
            detail="This needs the admin's own sign-in at /account (ADMIN_EMAIL), "
            "not the password.",
        )


def require_admin(
    credentials: HTTPBasicCredentials | None = Depends(basic),
    # Not Authorization: the browser already uses that header for the password.
    member_token: str | None = Header(default=None, alias="X-Member-Token"),
    db: Session = Depends(get_db),
) -> None:
    """404 when the admin page is off; else the password or the admin's sign-in."""
    if not settings.admin_page_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    if _is_admin_token(db, member_token):
        return
    if not settings.admin_enabled:
        # No password to ask for, so no Basic challenge: the browser would prompt.
        raise HTTPException(status_code=401, detail="Admin sign-in required.")
    _require_credentials(credentials)


def require_admin_page(
    credentials: HTTPBasicCredentials | None = Depends(basic),
) -> None:
    """For the page alone: open when the admin's sign-in is a way in, else the password."""
    if not settings.admin_page_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    if settings.admin_member_enabled:
        return  # a link cannot carry a header; admin.js sends the token with its fetch
    _require_credentials(credentials)


def require_admin_if_enabled(
    credentials: HTTPBasicCredentials | None = Depends(basic),
) -> None:
    """
    For the legacy JSON API and the OpenAPI pages (json_api.py).

    With ADMIN_PASSWORD set they need admin credentials; without it they stay
    open, as on a private tailnet.  An instance reachable from the internet
    must set ADMIN_PASSWORD (docs/service-design.md).
    """
    if settings.admin_enabled:
        _require_credentials(credentials)


router = APIRouter(dependencies=[Depends(require_admin)])
# The page alone, which holds no data.  Everything that returns data goes on `router`.
page = APIRouter(dependencies=[Depends(require_admin_page)])


# ── Schemas ───────────────────────────────────────────────────────────────────


class HealthOut(BaseModel):
    scheduler_running: bool
    check_interval_minutes: int
    last_check_at: dt.datetime | None
    """Newest live snapshot in the alert log (UTC)."""
    mailbox_enabled: bool
    ntfy_enabled: bool
    twilio_signature_validated: bool


class ChannelOut(BaseModel):
    channel: str
    sending: bool
    """False = collect-only: alerts are logged, not sent."""
    active_subscriptions: int


class CountsOut(BaseModel):
    subscriptions_active: int
    subscriptions_inactive: int
    snapshots: int
    alerts: int


class AdminSubscriptionOut(BaseModel):
    id: int
    channel: str
    recipient: str
    """The email address or phone number; masked for inReach."""
    address: str
    lat: float
    lon: float
    threshold: float | None
    active: bool
    created_at: dt.datetime | None
    last_alerted_at: dt.datetime | None


class AdminPairingOut(BaseModel):
    id: int
    conversation_masked: str
    sender_masked: str | None
    last_message: str | None
    first_seen_at: dt.datetime | None
    last_seen_at: dt.datetime | None


class AdminAlertOut(BaseModel):
    id: int
    checked_at: dt.datetime | None
    subscription_id: int | None
    address: str | None
    visibility_score: float | None
    kp_index: float | None
    ovation_prob: float | None
    cloud_cover: float | None
    alerted: bool


class AdminOverviewOut(BaseModel):
    generated_at: dt.datetime
    health: HealthOut
    channels: list[ChannelOut]
    counts: CountsOut
    subscriptions: list[AdminSubscriptionOut]
    pairings: list[AdminPairingOut]
    recent_alerts: list[AdminAlertOut]
    """Snapshots that alerted (or would have, collect-only), newest first."""


class LabelOut(BaseModel):
    score: float
    """What the model in use gives those conditions in full darkness, 0 to 100."""
    saw_aurora: bool


class WeightOut(BaseModel):
    factor: str
    in_use: float
    fitted: float
    """What a fit to today's labels gives."""


class ReliabilityOut(BaseModel):
    count: int
    mean_predicted: float
    observed_freq: float


class SkillOut(BaseModel):
    """How well a fit to today's labels does on labels it was not fitted to."""

    brier: float
    brier_of_average: float
    """The Brier score of always answering the share of sightings."""
    roc_auc: float
    reliability: list[ReliabilityOut]
    """Of the fit on its own labels, unlike the two scores above."""


class AdminCalibrationOut(BaseModel):
    in_use: CalibrationOut
    needed: int
    """Sightings, and blank nights, that opennight calibrate wants before it writes a fit."""
    seen: int
    blank: int
    waiting: int
    """Reports with no conditions yet: the fit skips them."""
    labels: list[LabelOut]
    weights: list[WeightOut]
    skill: SkillOut | None
    """None until there are enough labels of each kind to mean something."""


# ── Endpoints ─────────────────────────────────────────────────────────────────


@page.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC_DIR / "admin.html", headers=_PAGE_HEADERS)


def _mask_sender(sender: str | None) -> str | None:
    if not sender:
        return None
    return channels.mask_recipient(sender) if "@" in sender else sender[:40]


@router.get(
    "/api/admin/calibration",
    response_model=AdminCalibrationOut,
    tags=["admin"],
    summary="The labels so far, and what a fit to them would change.",
)
def calibration(request: Request, response: Response, db: Session = Depends(get_db)):
    # Here, not at the top: it loads scipy.stats, some 30 MB nothing else needs.
    from opennight.calibration import fit

    response.headers.update(_NO_STORE)
    cal = fit.calibrate(db)
    X, saw = fit.assemble_dataset(db)
    blank = cal.n_samples - cal.n_positive
    in_use = request.app.state.checker.calibration
    weights = {
        name: in_use.coefficients.get(name, 0.0) if in_use else hand
        for name, hand in cal.prior.items()
    }
    # Scored again from the logged conditions: a reconstructed night has no score
    # of its own, and an older one has the score of the model of that time.
    beta = np.array(list(weights.values()))
    scores = 100 * (
        fit.predict_proba(X, in_use.intercept, beta) if in_use else np.exp(X @ beta)
    )
    skill = None
    if min(cal.n_positive, blank) >= fit.MIN_PER_KIND:
        share = cal.n_positive / cal.n_samples
        skill = SkillOut(
            **cal.metrics["cv"],
            brier_of_average=share * (1 - share),
            reliability=cal.metrics["reliability"],
        )
    return AdminCalibrationOut(
        in_use=calibration_out(request),
        needed=fit.MIN_PER_KIND,
        seen=cal.n_positive,
        blank=blank,
        waiting=db.query(Observation)
        # What the daily look-up takes (backfill.link_pending): a stray Y has no place.
        .filter(
            Observation.alert_log_id.is_(None),
            Observation.lat.isnot(None),
            Observation.lon.isnot(None),
        )
        .count(),
        labels=[
            LabelOut(score=score, saw_aurora=bool(y))
            for score, y in zip(scores, saw, strict=True)
        ],
        weights=[
            WeightOut(
                factor=name,
                in_use=weights[name],
                fitted=fitted,
            )
            for name, fitted in cal.coefficients.items()
        ],
        skill=skill,
    )


@router.get(
    "/api/admin/overview",
    response_model=AdminOverviewOut,
    tags=["admin"],
    summary="Health, channels, subscriptions, pairings and recent alerts.",
)
def overview(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers.update(_NO_STORE)
    scheduler = request.app.state.scheduler

    subs = (
        db.query(Subscription)
        # A place its member took off their page is not one of theirs any more.
        .filter(Subscription.removed_at.is_(None))
        .order_by(Subscription.active.desc(), Subscription.id)
        .all()
    )
    live = db.query(AlertLog).filter(AlertLog.backfilled.isnot(True))
    newest = live.order_by(AlertLog.checked_at.desc()).first()

    subscribed = {
        s.recipient
        for s in subs
        if s.active and s.channel == channels.InReachNotifier.channel
    }
    pairings = [
        c
        for c in db.query(InReachConversation)
        .order_by(InReachConversation.last_seen_at.desc())
        .all()
        if c.conversation_key not in subscribed
    ]
    enabled = channels.enabled_channels()

    return AdminOverviewOut(
        generated_at=dt.datetime.now(dt.UTC),
        health=HealthOut(
            scheduler_running=bool(scheduler.running),
            check_interval_minutes=settings.check_interval_minutes,
            last_check_at=newest.checked_at if newest else None,
            mailbox_enabled=settings.imap_enabled,
            ntfy_enabled=bool(settings.ntfy_url),
            twilio_signature_validated=settings.twilio_validate_signature,
        ),
        channels=[
            ChannelOut(
                channel=ch,
                sending=on,
                active_subscriptions=sum(
                    1 for s in subs if s.active and s.channel == ch
                ),
            )
            for ch, on in enabled.items()
        ],
        counts=CountsOut(
            subscriptions_active=sum(1 for s in subs if s.active),
            subscriptions_inactive=sum(1 for s in subs if not s.active),
            snapshots=live.count(),
            alerts=live.filter(AlertLog.alerted.is_(True)).count(),
        ),
        subscriptions=[
            AdminSubscriptionOut(
                id=s.id,
                channel=s.channel,
                recipient=channels.mask_recipient(s.recipient)
                if s.channel == channels.InReachNotifier.channel
                else s.recipient,
                address=s.address,
                lat=s.lat,
                lon=s.lon,
                threshold=s.threshold,
                active=bool(s.active),
                created_at=s.created_at,
                last_alerted_at=s.last_alerted_at,
            )
            for s in subs
        ],
        pairings=[
            AdminPairingOut(
                id=c.id,
                conversation_masked=channels.mask_recipient(c.conversation_key),
                sender_masked=_mask_sender(c.sender),
                last_message=(c.last_message or "")[:120] or None,
                first_seen_at=c.first_seen_at,
                last_seen_at=c.last_seen_at,
            )
            for c in pairings
        ],
        recent_alerts=[
            AdminAlertOut(
                id=r.id,
                checked_at=r.checked_at,
                subscription_id=r.subscription_id,
                address=r.subscription.address if r.subscription is not None else None,
                visibility_score=r.visibility_score,
                kp_index=r.kp_index,
                ovation_prob=r.ovation_prob,
                cloud_cover=r.cloud_cover,
                alerted=True,
            )
            for r in live.filter(AlertLog.alerted.is_(True))
            .order_by(AlertLog.checked_at.desc())
            .limit(50)
        ],
    )


class PersonIn(BaseModel):
    email: str = Field(max_length=254)


class PersonOut(BaseModel):
    recipient_masked: str


def refuse_undoable(db: Session, address: str) -> None:
    """409 for an email address that the undo of a member's change goes back to."""
    moved = (
        db.query(Recipient)
        .filter(Recipient.undo_address == address, Recipient.undo_expires_at > utcnow())
        .first()
    )
    if moved is not None:
        # A new recipient at this address would stop that undo: the address is taken.
        raise HTTPException(
            status_code=409,
            detail="A member moved their alerts away from that address and can "
            "still undo it. Add it once the undo has run out.",
        )


# The invite is a mail to an address the admin typed: a stolen sign-in must
# not turn the server into a way to mail strangers.
_invite_budget = Budget(per_minute=10, per_day=100)


@router.post(
    "/api/admin/people",
    response_model=PersonOut,
    status_code=201,
    dependencies=[Depends(require_admin_member)],
    summary="Invite an address: they sign in at /account and add their places.",
)
def add_person(req: PersonIn, response: Response, db: Session = Depends(get_db)):
    """
    Make the address a member with no places, and mail it the invite.

    The person signs in at /account with a mailed code, as any member does,
    and adds their own places; they get no alerts before that.  An address
    that was invited and has no place yet is mailed the invite again.
    """
    response.headers.update(_NO_STORE)
    if not settings.email_enabled:
        # Without SMTP there is no invite, and no sign-in code after it.
        raise HTTPException(
            status_code=503,
            detail="Email is not set up on this server (SMTP_*), so nobody can be invited.",
        )
    try:
        address = channels.normalize_recipient(
            channels.EmailNotifier.channel, req.email
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    refuse_undoable(db, address)
    who = recipient_for(db, channels.EmailNotifier.channel, address)
    refused = None
    if who.barred_at is not None:
        refused = "That address's account is closed (opennight photos allow opens it)."
    elif (
        db.query(Subscription)
        .filter(Subscription.recipient_id == who.id, Subscription.removed_at.is_(None))
        .first()
    ):
        refused = (
            "That address already has places. They sign in at /account to change them."
        )
    if refused:
        db.rollback()
        raise HTTPException(status_code=409, detail=refused)
    wait = _invite_budget.take()
    if wait is not None:
        db.rollback()
        raise too_many(wait, "invites")
    # Before the mail: no write lock is held while the mail server answers.
    db.commit()
    masked = channels.mask_recipient(address)
    try:
        # Not an alert, so it does not go through deliver(), like the member mails.
        channels.get_notifier(channels.EmailNotifier.channel).send(
            address,
            messages.INVITE_SUBJECT,
            messages.format_invite(
                f"{settings.public_base_url}/account", settings.admin_email
            ),
        )
    except Exception as exc:
        log.error("The invite to %s was not sent: %s", masked, exc)
        raise HTTPException(
            status_code=502,
            detail="The address is added, but the invite could not be sent. "
            "Press Invite again to send it.",
        ) from exc
    log.info("The admin invited %s.", masked)
    return PersonOut(recipient_masked=masked)
