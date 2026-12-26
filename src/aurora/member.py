"""
The member page: a subscriber signs in with a link and changes their own alerts.

    GET   /manage                          the page (static HTML)
    POST  /api/member/link                 mail me my sign-in link
    GET   /api/member/me                   my address and my subscriptions
    PATCH /api/member/subscriptions/{id}   threshold, drive limit, on or off
    POST  /api/member/pause                turn all my subscriptions off
    POST  /api/member/token                new link; the old one stops working

**Off by default.**  With ``PUBLIC_BASE_URL`` unset every route here answers 404.

There are no passwords.  The link is ``<PUBLIC_BASE_URL>/manage#<token>``: the
part after ``#`` never reaches a server or a log.  The page's script keeps the
token in the browser and sends it as ``Authorization: Bearer``; no cookie, so
another site cannot act as the member.  Why, and what a leaked link can do, is
in docs/service-design.md.

Two routers.  ``router`` needs a valid token and every query on it filters on
that member's ``Recipient.id``.  ``open`` needs none: the page itself, which
holds no data, and the link request, which answers the same for any address.
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from aurora import messages, notify, reach
from aurora.config import settings
from aurora.db import Recipient, Subscription, get_db, new_token
from aurora.email_channel import normalize_address
from aurora.public_api import CONTENT_SECURITY_POLICY, STATIC_DIR, Budget

log = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False)
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # The token is in the fragment, which is never sent; this covers the rest.
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
}

# The link request is open to anyone who can reach the server, and each mail
# comes out of the allowance the alerts need: one an hour per address, and a
# cap for the whole server (5 a minute, 100 a day).
# shortcut: in memory, so both reset on restart; move to the database if a restart is ever used to get around them.
_LINK_GAP_S = 3600.0
_link_sent: dict[str, float] = {}
_link_budget = Budget(per_minute=5, per_day=100)
LINK_ANSWER = (
    "If that address gets alerts from this server, a sign-in link is on its way. "
    "It is sent at most once an hour."
)


def reset() -> None:
    """Forget when links were sent (tests)."""
    _link_sent.clear()
    _link_budget._calls.clear()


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
        .filter(Recipient.manage_token == credentials.credentials)
        .first()
        if credentials
        else None
    )
    if member is None:
        raise HTTPException(
            status_code=401,
            detail="Sign in with the link from your email.",
            headers=_NO_STORE | {"WWW-Authenticate": "Bearer"},
        )
    return member


def _no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


open = APIRouter(dependencies=[Depends(require_enabled)])
router = APIRouter(
    prefix="/api/member",
    tags=["member"],
    dependencies=[Depends(require_member), Depends(_no_store)],
)


# ── Schemas ───────────────────────────────────────────────────────────────────


class LinkRequest(BaseModel):
    email: str = Field(max_length=254)


class LinkOut(BaseModel):
    detail: str = LINK_ANSWER


class SubscriptionOut(BaseModel):
    id: int
    address: str
    """The place as it was typed when subscribing."""
    threshold: float
    max_drive_minutes: int | None
    active: bool


class MemberOut(BaseModel):
    channel: str
    address: str
    subscriptions: list[SubscriptionOut]


class SubscriptionPatch(BaseModel):
    """Only the fields that are sent change.  The defaults are never applied."""

    threshold: float = Field(default=30.0, ge=0, le=100)
    max_drive_minutes: int | None = Field(
        default=None, ge=0, le=reach.MAX_DRIVE_MINUTES
    )
    """Reach radius in minutes of driving; null or 0 turns reach off."""
    active: bool = True

    @field_validator("max_drive_minutes")
    @classmethod
    def _zero_is_off(cls, v: int | None) -> int | None:
        return v or None


class TokenOut(BaseModel):
    token: str


def _subscription_out(sub: Subscription) -> SubscriptionOut:
    return SubscriptionOut(
        id=sub.id,
        address=sub.address,
        threshold=sub.threshold,
        max_drive_minutes=sub.max_drive_minutes,
        active=bool(sub.active),
    )


def _member_out(db: Session, member: Recipient) -> MemberOut:
    subs = (
        db.query(Subscription)
        .filter(Subscription.recipient_id == member.id)
        .order_by(Subscription.id)
    )
    return MemberOut(
        channel=member.channel,
        address=member.address,
        subscriptions=[_subscription_out(s) for s in subs],
    )


# ── Open: the page and the link request ───────────────────────────────────────


@open.get("/manage", include_in_schema=False)
def manage_page():
    return FileResponse(STATIC_DIR / "manage.html", headers=_PAGE_HEADERS)


def _mail_link(address: str, token: str) -> None:
    """Send the sign-in link.  Not an alert, so it does not go through deliver()."""
    link = f"{settings.public_base_url}/manage#{token}"
    try:
        notify.get_notifier("email").send(
            address, messages.SIGN_IN_SUBJECT, messages.format_sign_in(link)
        )
    except Exception as exc:
        log.error(
            "Sign-in link to %s was not sent: %s", notify.mask_recipient(address), exc
        )
        # Let them ask again; the server-wide cap still bounds the retries.
        _link_sent.pop(address, None)


@open.post(
    "/api/member/link",
    response_model=LinkOut,
    status_code=202,
    tags=["member"],
    summary="Mail a sign-in link to an address that already gets email alerts.",
    dependencies=[Depends(_no_store)],
)
def request_link(
    req: LinkRequest, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """
    Mail the member's link, if the address is an email recipient.

    The answer is the same whether or not it is, so this cannot be used to
    find out who is subscribed, and nothing is ever mailed to a stranger.
    """
    try:
        address = normalize_address(req.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    member = db.query(Recipient).filter_by(channel="email", address=address).first()
    now = time.monotonic()
    if member is None or now - _link_sent.get(address, -_LINK_GAP_S) < _LINK_GAP_S:
        return LinkOut()
    if not settings.email_enabled:
        # Collect-only would write the link to the log; a link must only be mailed.
        log.warning("Sign-in link asked for, but SMTP is not configured.")
    elif _link_budget.take() is not None:
        log.warning("Sign-in link not sent: the server-wide cap is reached.")
    else:
        _link_sent[address] = now
        # After the response, so a known address does not answer more slowly.
        background.add_task(_mail_link, address, member.manage_token)
    return LinkOut()


# ── Signed in ─────────────────────────────────────────────────────────────────


@router.get("/me", response_model=MemberOut, summary="My address and subscriptions.")
def me(member: Recipient = Depends(require_member), db: Session = Depends(get_db)):
    return _member_out(db, member)


@router.patch(
    "/subscriptions/{subscription_id}",
    response_model=SubscriptionOut,
    summary="Change one of my subscriptions: threshold, drive limit, on or off.",
)
def update_subscription(
    subscription_id: int,
    patch: SubscriptionPatch,
    member: Recipient = Depends(require_member),
    db: Session = Depends(get_db),
):
    sub = (
        db.query(Subscription)
        .filter(
            Subscription.id == subscription_id, Subscription.recipient_id == member.id
        )
        .first()
    )
    if sub is None:
        # The same for an id that does not exist and for someone else's.
        raise HTTPException(status_code=404, detail="No such subscription.")
    for name, value in patch.model_dump(exclude_unset=True).items():
        setattr(sub, name, value)
    db.commit()
    return _subscription_out(sub)


@router.post(
    "/pause", response_model=MemberOut, summary="Turn all my subscriptions off."
)
def pause(member: Recipient = Depends(require_member), db: Session = Depends(get_db)):
    db.query(Subscription).filter(Subscription.recipient_id == member.id).update(
        {Subscription.active: False}
    )
    db.commit()
    return _member_out(db, member)


@router.post(
    "/token",
    response_model=TokenOut,
    summary="Replace my sign-in link. The old link and other browsers stop working.",
)
def replace_token(
    member: Recipient = Depends(require_member), db: Session = Depends(get_db)
):
    member.manage_token = new_token()
    db.commit()
    # The link mailed within the last hour is dead now: let them ask for the new one.
    _link_sent.pop(member.address, None)
    return TokenOut(token=member.manage_token)
