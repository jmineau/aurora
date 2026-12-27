"""
Admin page for whoever hosts this instance: read-only skeleton.

    GET /admin                 the page (static HTML)
    GET /api/admin/overview    health, channels, subscriptions, pairings, alert log

**Off by default.**  With ``ADMIN_PASSWORD`` and ``ADMIN_EMAIL`` unset every
route here answers 404, so an instance that never configured it exposes
nothing.  There are two ways in:

- ``ADMIN_PASSWORD``: HTTP Basic credentials (user ``admin``, that password);
  the browser asks once and then sends them with the page's own fetches.
- ``ADMIN_EMAIL`` with the member page on: the sign-in token of the member
  with that address, sent by the page in ``X-Member-Token``.  The page itself
  (the ``page`` router) is then served to anyone, since a link cannot carry a
  header and the page holds no data.

Why Basic auth, and what must be added before this page gets buttons that
change anything, is in docs/service-design.md.

Even for the admin, recipients are masked and inReach reply tokens and
conversation ids are never sent in full: they are capabilities (anyone holding
one can message the device), and this page may be open on a shared screen.
"""

from __future__ import annotations

import datetime as dt
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from sqlalchemy.orm import Session

from aurora.channels import notify
from aurora.config import settings
from aurora.db import (
    AlertLog,
    InReachConversation,
    Observation,
    Recipient,
    Subscription,
    get_db,
)
from aurora.web.web_common import (
    CONTENT_SECURITY_POLICY,
    STATIC_DIR,
    CalibrationOut,
    calibration_out,
)

basic = HTTPBasic(auto_error=False, realm="aurora admin")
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
            headers={"WWW-Authenticate": 'Basic realm="aurora admin", charset="UTF-8"'},
        )


def is_admin_member(member: Recipient | None) -> bool:
    """Return True when this member is the one ADMIN_EMAIL names."""
    return bool(
        settings.admin_member_enabled
        and member is not None
        and member.channel == notify.EmailNotifier.channel
        and member.address == settings.admin_email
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
    if (
        settings.admin_member_enabled
        and member_token
        and is_admin_member(
            db.query(Recipient).filter(Recipient.manage_token == member_token).first()
        )
    ):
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
    calibration: CalibrationOut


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
    observations: int


class AdminSubscriptionOut(BaseModel):
    id: int
    channel: str
    recipient_masked: str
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


# ── Endpoints ─────────────────────────────────────────────────────────────────


@page.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC_DIR / "admin.html", headers=_PAGE_HEADERS)


def _mask_sender(sender: str | None) -> str | None:
    if not sender:
        return None
    return notify.mask_recipient(sender) if "@" in sender else sender[:40]


@router.get(
    "/api/admin/overview",
    response_model=AdminOverviewOut,
    tags=["admin"],
    summary="Everything the admin page shows, recipients masked.",
)
def overview(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers.update(_NO_STORE)
    scheduler = request.app.state.scheduler

    subs = (
        db.query(Subscription)
        .order_by(Subscription.active.desc(), Subscription.id)
        .all()
    )
    live = db.query(AlertLog).filter(AlertLog.backfilled.isnot(True))
    newest = live.order_by(AlertLog.checked_at.desc()).first()

    subscribed = {
        s.recipient
        for s in subs
        if s.active and s.channel == notify.InReachNotifier.channel
    }
    pairings = [
        c
        for c in db.query(InReachConversation)
        .order_by(InReachConversation.last_seen_at.desc())
        .all()
        if c.conversation_key not in subscribed
    ]
    enabled = notify.enabled_channels()

    return AdminOverviewOut(
        generated_at=dt.datetime.now(dt.UTC),
        health=HealthOut(
            scheduler_running=bool(scheduler.running),
            check_interval_minutes=settings.check_interval_minutes,
            last_check_at=newest.checked_at if newest else None,
            mailbox_enabled=settings.imap_enabled,
            ntfy_enabled=bool(settings.ntfy_url),
            twilio_signature_validated=settings.twilio_validate_signature,
            calibration=calibration_out(request),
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
            observations=db.query(Observation).count(),
        ),
        subscriptions=[
            AdminSubscriptionOut(
                id=s.id,
                channel=s.channel,
                recipient_masked=notify.mask_recipient(s.recipient),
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
                conversation_masked=notify.mask_recipient(c.conversation_key),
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
