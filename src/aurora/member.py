"""
The member page: a subscriber signs in with a link and changes their own alerts.

    GET   /account                         the page (static HTML)
    POST  /api/member/link                 mail me my sign-in link
    GET   /api/member/me                   my address and my subscriptions
    PATCH /api/member/subscriptions/{id}   threshold, drive limit, on or off
    POST  /api/member/pause                turn all my subscriptions off
    POST  /api/member/token                new link; the old one stops working
    POST  /api/member/email                mail a confirm link to a new address
    POST  /api/member/email/confirm        the new address agrees: change it
    POST  /api/member/email/undo           the old address takes the change back

**Off by default.**  With ``PUBLIC_BASE_URL`` unset every route here answers 404.

There are no passwords.  The link is ``<PUBLIC_BASE_URL>/account#<token>``: the
part after ``#`` never reaches a server or a log.  The page's script keeps the
token in the browser and sends it as ``Authorization: Bearer``; no cookie, so
another site cannot act as the member.  Why, and what a leaked link can do, is
in docs/service-design.md.

Two routers.  ``router`` needs a valid token and every query on it filters on
that member's ``Recipient.id``.  ``open`` needs none: the page itself, which
holds no data, the link request, which answers the same for any address, and
the confirmation and the undo of an email change, which need the token mailed
to the new and to the old address.
"""

from __future__ import annotations

import datetime as dt
import logging
import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aurora import messages, notify, reach
from aurora.config import settings
from aurora.db import (
    Observation,
    Recipient,
    Subscription,
    get_db,
    new_token,
    utcnow,
)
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

# The link request is open to anyone who can reach the server, and the confirm
# link of an email change goes to an address a member typed.  Each of those
# mails comes out of the allowance the alerts need: a sign-in link once an hour
# per address, a confirm link once an hour per member and address, and one cap
# on both for the whole server (5 a minute, 100 a day).
# shortcut: in memory, so both reset on restart; move to the database if a restart is ever used to get around them.
_LINK_GAP_S = 3600.0
_link_sent: dict[str, float] = {}
_link_budget = Budget(per_minute=5, per_day=100)
LINK_ANSWER = (
    "If that address gets alerts from this server, a sign-in link is on its way. "
    "It is sent at most once an hour."
)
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
        raise _signed_out()
    return member


def _signed_out() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Sign in with the link from your email.",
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


def _write(db: Session, member: Recipient, values: dict) -> bool:
    """
    Change *member*'s row, but only if its sign-in token is still the one read.

    A request reads the row and writes it in separate steps, and another
    request can finish in between.  A confirm, an undo and "New link" each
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


class ConfirmRequest(BaseModel):
    token: str = Field(max_length=100)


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


@open.get("/account", include_in_schema=False)
def account_page():
    return FileResponse(STATIC_DIR / "account.html", headers=_PAGE_HEADERS)


def _may_mail(key: str) -> bool:
    """Take one link mail from the limits; False if it may not go.  *key* names its hour."""
    now = time.monotonic()
    if now - _link_sent.get(key, -_LINK_GAP_S) < _LINK_GAP_S:
        return False
    if not settings.email_enabled:
        # Collect-only would write the link to the log; a link must only be mailed.
        log.warning("A member link was asked for, but SMTP is not configured.")
        return False
    if _link_budget.take() is not None:
        log.warning("Member link not sent: the server-wide cap is reached.")
        return False
    _link_sent[key] = now
    return True


def _mail(address: str, subject: str, body: str, key: str = "") -> None:
    """Send a member mail.  Not an alert, so it does not go through deliver()."""
    try:
        notify.get_notifier("email").send(address, subject, body)
    except Exception as exc:
        log.error(
            '"%s" to %s was not sent: %s', subject, notify.mask_recipient(address), exc
        )
        # Let them ask again; the server-wide cap still bounds the retries.
        _link_sent.pop(key, None)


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
    if member is not None and _may_mail(address):
        link = f"{settings.public_base_url}/account#{member.manage_token}"
        # After the response, so a known address does not answer more slowly.
        background.add_task(
            _mail,
            address,
            messages.SIGN_IN_SUBJECT,
            messages.format_sign_in(link),
            address,
        )
    return LinkOut()


def _move(db: Session, member: Recipient, new: str, undo: dict) -> str:
    """
    Make *new* the member's address everywhere it is stored; the caller commits.

    Every sign-in link and a change that was waiting stop with it, and *undo*
    sets or clears the way back.  Returns the new sign-in token.  404 if the
    link was overtaken by another request, and 409, with nothing changed, if
    another email recipient has the address.
    """
    old, token = member.address, new_token()
    values = {Recipient.address: new, Recipient.manage_token: token}
    try:
        # UNIQUE (channel, address): refused if someone else gets alerts there.
        moved = _write(db, member, values | _NO_PENDING | undo)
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
    # Every sign-in link mailed there before is dead: let it ask for a new one.
    _link_sent.pop(new, None)
    return token


@open.post(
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
    token, since every older one stops working.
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
            messages.format_email_changed(notify.mask_recipient(new), link),
        )
    return TokenOut(token=token)


@open.post(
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
    db.commit()
    if settings.email_enabled:
        background.add_task(
            _mail,
            left,
            messages.EMAIL_UNDONE_SUBJECT,
            messages.format_email_undone(notify.mask_recipient(back)),
        )
    return TokenOut(token=token)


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
    token = new_token()
    # Whoever had the old link may have asked for an email change with it.
    # The undo of a confirmed change stays: it belongs to the old mailbox.
    if not _write(db, member, {Recipient.manage_token: token} | _NO_PENDING):
        raise _signed_out()
    db.commit()
    # The link mailed within the last hour is dead now: let them ask for the new one.
    _link_sent.pop(member.address, None)
    return TokenOut(token=token)


@router.post(
    "/email",
    response_model=LinkOut,
    status_code=202,
    summary="Mail a confirm link to a new address. Nothing changes until it is confirmed.",
)
def request_email_change(
    req: LinkRequest,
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
    # The hour is this member's own, not the one the address's sign-in link
    # uses: sharing it would show whether the address is a member's, and let
    # one member hold up another's sign-in link.  A space is in no address.
    key = f"{member.id} {address}"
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
    return LinkOut(detail=EMAIL_ANSWER)
