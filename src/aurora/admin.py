"""Admin page for whoever hosts this instance: read-only skeleton.

    GET /admin                 the page (static HTML)
    GET /api/admin/overview    health, channels, subscriptions, pairings, alert log

**Off by default.**  With ``ADMIN_PASSWORD`` unset every route here answers 404,
so an instance that never configured it exposes nothing.  With it set, both
routes need HTTP Basic credentials (``ADMIN_USER`` / ``ADMIN_PASSWORD``); the
browser asks once and then sends them with the page's own fetches.  Why Basic
auth, and what must be added before this page gets buttons that change
anything, is in docs/service-design.md.

Even for the admin, recipients are masked and inReach reply tokens and
conversation ids are never sent in full: they are capabilities (anyone holding
one can message the device), and this page may be open on a shared screen.
"""

from __future__ import annotations

import datetime as dt
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from sqlalchemy.orm import Session

from aurora import notify
from aurora.config import settings
from aurora.db import AlertLog, InReachConversation, Observation, Subscription, get_db
from aurora.public_api import STATIC_DIR, CalibrationOut

_basic = HTTPBasic(auto_error=False, realm="aurora admin")
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


def require_admin(credentials: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    """404 when the admin page is not configured, 401 without valid credentials."""
    if not settings.admin_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    ok = (
        credentials is not None
        # Compare both, always, in constant time: no early exit on the username.
        and secrets.compare_digest(credentials.username.encode(), settings.admin_user.encode())
        & secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
    )
    if not ok:
        raise HTTPException(
            status_code=401,
            detail="Admin credentials required.",
            headers={"WWW-Authenticate": 'Basic realm="aurora admin", charset="UTF-8"'},
        )


router = APIRouter(dependencies=[Depends(require_admin)])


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
    instance_name: str
    health: HealthOut
    channels: list[ChannelOut]
    counts: CountsOut
    subscriptions: list[AdminSubscriptionOut]
    pairings: list[AdminPairingOut]
    recent_alerts: list[AdminAlertOut]
    """Snapshots that alerted (or would have, collect-only), newest first."""
    recent_checks: list[AdminAlertOut]
    """The newest snapshots of any outcome."""


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC_DIR / "admin.html", headers=_NO_STORE)


def _mask_sender(sender: str | None) -> str | None:
    if not sender:
        return None
    return notify.mask_recipient(sender) if "@" in sender else sender[:40]


def _alert_out(row: AlertLog) -> AdminAlertOut:
    return AdminAlertOut(
        id=row.id, checked_at=row.checked_at, subscription_id=row.subscription_id,
        address=row.subscription.address if row.subscription is not None else None,
        visibility_score=row.visibility_score, kp_index=row.kp_index,
        ovation_prob=row.ovation_prob, cloud_cover=row.cloud_cover, alerted=bool(row.alerted),
    )


@router.get("/api/admin/overview", response_model=AdminOverviewOut, tags=["admin"],
            summary="Everything the admin page shows, recipients masked.")
def overview(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers.update(_NO_STORE)
    checker = request.app.state.checker
    scheduler = request.app.state.scheduler
    cal = checker.calibration

    subs = db.query(Subscription).order_by(Subscription.active.desc(), Subscription.id).all()
    live = db.query(AlertLog).filter(AlertLog.backfilled.isnot(True))
    newest = live.order_by(AlertLog.checked_at.desc()).first()

    subscribed = {s.recipient for s in subs if s.active and s.channel == notify.InReachNotifier.channel}
    pairings = [
        c for c in db.query(InReachConversation).order_by(InReachConversation.last_seen_at.desc()).all()
        if c.conversation_key not in subscribed
    ]
    enabled = notify.enabled_channels()

    return AdminOverviewOut(
        generated_at=dt.datetime.now(dt.timezone.utc),
        instance_name=settings.instance_name,
        health=HealthOut(
            scheduler_running=bool(scheduler.running),
            check_interval_minutes=settings.check_interval_minutes,
            last_check_at=newest.checked_at if newest else None,
            mailbox_enabled=settings.imap_enabled,
            ntfy_enabled=bool(settings.ntfy_url),
            twilio_signature_validated=settings.twilio_validate_signature,
            calibration=(
                CalibrationOut(active=True, n_samples=cal.n_samples, n_positive=cal.n_positive,
                               trained_at=cal.trained_at)
                if cal is not None else CalibrationOut(active=False)
            ),
        ),
        channels=[
            ChannelOut(channel=ch, sending=on,
                       active_subscriptions=sum(1 for s in subs if s.active and s.channel == ch))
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
                id=s.id, channel=s.channel, recipient_masked=notify.mask_recipient(s.recipient),
                address=s.address, lat=s.lat, lon=s.lon, threshold=s.threshold, active=bool(s.active),
                created_at=s.created_at, last_alerted_at=s.last_alerted_at,
            )
            for s in subs
        ],
        pairings=[
            AdminPairingOut(
                id=c.id, conversation_masked=notify.mask_recipient(c.conversation_key),
                sender_masked=_mask_sender(c.sender),
                last_message=(c.last_message or "")[:120] or None,
                first_seen_at=c.first_seen_at, last_seen_at=c.last_seen_at,
            )
            for c in pairings
        ],
        recent_alerts=[
            _alert_out(r) for r in
            live.filter(AlertLog.alerted.is_(True)).order_by(AlertLog.checked_at.desc()).limit(50)
        ],
        recent_checks=[_alert_out(r) for r in live.order_by(AlertLog.checked_at.desc()).limit(20)],
    )
