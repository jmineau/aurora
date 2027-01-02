"""
The aurora mailbox: inReach pairing requests and Y/N replies over IMAP.

An inReach has no address we can push to, but every message it (or the Garmin
Messenger app) sends to an email address arrives with a reply link carrying a
per-message token (``inreach.extract_token``).  The scheduler calls
``poll_job`` every ``IMAP_POLL_SECONDS``; it reads unseen Garmin mail and, per
message, reads Garmin's reply page for the token (a free GET) to learn the
stable conversation, then:

* records the newest token and message guid on that ``InReachConversation``
  (always, so the next alert replies to the most recent message);
* **reply**: a subscription uses the conversation and the first word parses as
  Y/N (``observations.parse_reply``) → an ``Observation`` with
  ``source="inreach_reply"``, linked to the latest alerted snapshot for the
  conversation, exactly like the SMS webhook does for a phone number;
* **pairing**: no active subscription uses the conversation → it is listed at
  ``GET /pairings`` with its token so the owner can finish
  with ``POST /subscribe``.

If the page can't be read (token expired, page changed) the token is matched
against the tokens already stored.  An unknown token stays unseen for the next
poll while Garmin is down (unreachable, or HTTP 5xx or 429 for mail of the last
week).  Processed mail is marked seen; other mail
in the folder is left alone.

Email subscribers (``channel="email"``) reply to the alert directly: after the
Garmin pass, ``_process_email_reply`` handles unseen mail from each email
subscriber's address (one with a place that is on, or alerted in the last 24
hours), and a leading Y/N becomes an ``Observation`` with
``source="email_reply"``.  Only when the mail provider confirmed the sender
(``sender_confirmed``): anyone can write any address into ``From``.  Anything
else from them is marked seen and logged.  Nothing is ever sent back to the device from here
(each message costs satellite allowance).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import email
import email.message
import email.policy
import email.utils
import functools
import imaplib
import logging
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import cast

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from opennight import channels
from opennight.channels.base import NotifierError
from opennight.channels.inreach import (
    GarminUnavailable,
    InReachNotifier,
    ReplyPage,
    extract_token,
    find_conversation,
    record_page,
)
from opennight.config import settings
from opennight.db import Recipient, SessionLocal, Subscription, utcnow
from opennight.observations import (
    _REPLY_WINDOW,
    _naive_utc,
    parse_reply,
    record_observation,
)

log = logging.getLogger(__name__)

INREACH_SOURCE = "inreach_reply"
EMAIL_SOURCE = "email_reply"
# Mail from an inReach or the Garmin Messenger app comes from garmin.com and
# carries an inreachlink.com reply link; searching server-side for either keeps
# us from downloading the rest of the mailbox.
_GARMIN = ("OR", "FROM", '"garmin.com"', "BODY", '"inreachlink.com"')
# How old a mail may be and still be tried again when Garmin answers HTTP 5xx or
# 429: it may answer an expired token that way, which would never end.
_RETRY_FOR = dt.timedelta(days=7)


@dataclass(frozen=True)
class InboxResult:
    action: str  # "observation" | "message" | "pairing" | "ignored"
    key: str | None = None  # conversation key (or the unresolved token, for "ignored")
    saw_aurora: bool | None = None


# ── Parsing (pure) ────────────────────────────────────────────────────────────


_TEXT_BYTES = 64_000  # how much of a mail's body is read


def message_text(msg: email.message.Message) -> str:
    """Plain-text body of an email (HTML stripped if there is no text part)."""
    if isinstance(msg, email.message.EmailMessage):
        part = msg.get_body(preferencelist=("plain", "html"))
    else:  # compat32 Message
        part = next(
            (
                p
                for p in msg.walk()
                if p.get_content_type() in ("text/plain", "text/html")
            ),
            None,
        )
    if part is None:
        return ""
    # A reply is a few words, and Garmin puts its link right under the
    # message: the start is enough, and reading the tags of a mail of
    # megabytes would take seconds.
    payload = cast(bytes, part.get_payload(decode=True) or b"")[:_TEXT_BYTES]
    try:
        content = payload.decode(part.get_content_charset() or "utf-8", "replace")
    except (LookupError, ValueError):
        # A charset Python does not know (unknown-8bit) or cannot read text with (idna).
        content = payload.decode("utf-8", "replace")
    if part.get_content_subtype() == "html":
        reader = _HtmlText()
        reader.feed(content)
        reader.close()
        content = "".join(reader.text)
    return content.strip()


_NOT_A_HEADER = re.compile(rb"^(?![!-9;-~]+:|[ \t])", re.M)
_PARSED = re.compile(
    rb"^(?:from|content-(?:type|disposition|transfer-encoding)):.*(?:\n[ \t].*)*",
    re.I | re.M,
)


def _is_readable(raw: bytes) -> bool:
    """
    Whether Python reads this mail as the provider did, and in a short time.

    Python ends the headers at a line that is none ("From : a@example.com") and
    at a lone carriage return, where a mail server may read on and see another
    sender.  Its parser takes seconds for one long line, and fails on many
    brackets; no real mail comes near these limits.
    """
    text = raw.replace(b"\r\n", b"\n")
    head = text.partition(b"\n\n")[0]
    if len(head) > 200_000 or b"\r" in head or _NOT_A_HEADER.search(head):
        return False
    # The parts of the body have such lines too.
    lines = _PARSED.findall(text.replace(b"\r", b"\n"))
    return sum(map(len, lines)) <= 10_000 and all(
        len(line) <= 1_000 and line.count(b"(") <= 50 for line in lines
    )


_PLAIN_QUOTES = re.compile(r'="([^";\\()]*)"')
_DMARC = re.compile(r"(?<![\w.-])dmarc=(\w+)")
_DMARC_RESULT = re.compile(r";\s*dmarc=")
_DMARC_FROM = re.compile(r"(?<![\w.-])header\.from=([^\s;]+)")


def sender_confirmed(msg: email.message.Message, address: str) -> bool:
    """
    Whether the mail provider confirmed that *address*'s domain sent this mail.

    The provider writes what it found in ``Authentication-Results`` headers
    (RFC 8601) above those that came with the mail, which the sender may have
    made up.  It may write several, so all of the topmost server's are read.

    The sender also chooses parts of the provider's own: a mailbox may be called
    "; dmarc=pass", a DKIM selector /dmarc=pass/.  So every DMARC result in them
    must be a pass, and every domain it is for must be *address*'s.  And for a
    mail the provider wrote no result for, one must stand where a result does,
    after a semicolon, with no quotes but those around a plain value.

    That is not enough with a provider that writes no result and copies a
    semicolon from the sender without quotes, nor with one that writes no
    ``Authentication-Results`` at all: then the topmost is the sender's own.
    """
    # The raw values: reading them would decode =?utf-8?q?...?=.
    fields = [
        str(value).lower()
        for name, value in msg.raw_items()
        if name.lower() == "authentication-results"
    ]
    servers = [field.partition(";")[0].strip() for field in fields]
    text = _PLAIN_QUOTES.sub(
        r"=\1",
        ";".join(
            f for f, server in zip(fields, servers, strict=True) if server == servers[0]
        ),
    )
    domain = address.rpartition("@")[2].lower()
    return (
        '"' not in text
        and _DMARC_RESULT.search(text) is not None
        and set(_DMARC.findall(text)) == {"pass"}
        and {by.strip("])") for by in _DMARC_FROM.findall(text)} == {domain}
    )


def _only_from(msg: email.message.Message, address: str) -> bool:
    """
    Whether the mail has one ``From`` line, and it ends with *address*.

    Some versions of Python take "a@example.com;.evil.org" for a@example.com.
    """
    lines = [str(v) for name, v in msg.raw_items() if name.lower() == "from"]
    return len(lines) == 1 and lines[0].lower().rstrip("> \t\r\n").endswith(address)


class _HtmlText(HTMLParser):
    """
    The text of an HTML mail, read in one pass.

    A link keeps its href, so the reply link is still in the text; br, /p and
    /div end a line; what is inside head, style, title or script is left out,
    because it is not the message and comes before it.
    """

    _NOT_TEXT = frozenset({"head", "style", "title", "script"})

    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self._inside = 0  # how many _NOT_TEXT elements are open

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._NOT_TEXT:
            self._inside += 1
        elif tag == "body":
            self._inside = 0  # a head that was never closed ends here
        href = dict(attrs).get("href") if tag == "a" else None
        self.text.append(f" {href} " if href else "\n" if tag == "br" else " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._NOT_TEXT:
            self._inside = max(self._inside - 1, 0)
        self.text.append("\n" if tag in ("p", "div") else " ")

    def handle_data(self, data: str) -> None:
        if not self._inside:
            self.text.append(data)


# ── Processing one message ────────────────────────────────────────────────────


def process_message(
    db: Session,
    msg: email.message.Message,
    resolve: Callable[[str], ReplyPage] | None = None,
) -> InboxResult:
    """
    Turn one Garmin email into an observation, a pairing, or nothing.

    *resolve* reads Garmin's reply page for a token (default: the inReach
    notifier's).  Network errors propagate, and so does GarminUnavailable for a
    token we don't know (until the mail is _RETRY_FOR old), so the mail stays
    unseen and is retried on the next poll.
    """
    text = message_text(msg)
    token = extract_token(text)
    subject = str(msg.get("Subject", ""))[:120]
    if token is None:
        log.info("Mail from Garmin without an inReach reply link; skipping.")
        return InboxResult("ignored")

    first_line = text.splitlines()[0][:160] if text else ""
    if resolve is None:
        inreach = cast(InReachNotifier, channels.get_notifier(InReachNotifier.channel))
        resolve = inreach.resolve
    try:
        page = resolve(token)
    except NotifierError as exc:
        conv = find_conversation(db, token)
        if conv is None:
            if isinstance(exc, GarminUnavailable) and _is_recent(msg):
                raise
            log.warning(
                "An inReach token could not be resolved (%s); skipping this mail.",
                exc,
            )
            return InboxResult("ignored", token)
        log.warning(
            "An inReach token did not resolve (%s); matched a stored conversation.",
            exc,
        )
    else:
        conv = record_page(
            db, page, token, sender=subject or None, last_message=first_line or None
        )
    db.commit()
    key = conv.conversation_key

    subs = (
        db.query(Subscription)
        .filter(
            Subscription.channel == InReachNotifier.channel,
            Subscription.recipient == key,
        )
        .all()
    )
    saw = parse_reply(text)

    if subs and saw is not None:
        record_observation(
            db,
            saw_aurora=saw,
            observed_at=_sent_at(msg),
            recipient=key,
            source=INREACH_SOURCE,
            link="reply",
        )
        log.info("inReach reply in conversation %s recorded: saw_aurora=%s", key, saw)
        return InboxResult("observation", key, saw)

    if any(s.active for s in subs):
        log.info(
            "Message in paired inReach conversation %s is not a Y/N reply.",
            key,
        )
        return InboxResult("message", key)

    log.info(
        "inReach pairing request: conversation %s. Pair it on the admin page, or "
        "subscribe with its token from GET /pairings.",
        key,
    )
    return InboxResult("pairing", key)


def _sent_at(msg: email.message.Message):
    """Return the email's Date header as a datetime, or None (→ now)."""
    try:
        return (
            email.utils.parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else None
        )
    except (TypeError, ValueError):
        return None


def _is_recent(msg: email.message.Message) -> bool:
    """Whether the email's Date is within _RETRY_FOR of now; False without a usable one."""
    sent = _sent_at(msg)
    return sent is not None and abs(utcnow() - _naive_utc(sent)) < _RETRY_FOR


# ── IMAP polling ──────────────────────────────────────────────────────────────


def _connect() -> imaplib.IMAP4:
    # Without a context imaplib accepts any certificate.
    conn = imaplib.IMAP4_SSL(
        settings.imap_host,
        settings.imap_port,
        ssl_context=ssl.create_default_context(),
        timeout=30,
    )
    conn.login(settings.imap_user, settings.imap_password)
    return conn


def _process_unseen(
    conn: imaplib.IMAP4,
    session_factory: Callable[[], Session],
    criteria: tuple[str, ...],
    handle: Callable[[Session, email.message.Message], InboxResult | None],
) -> list[InboxResult]:
    """
    Run *handle* on every unseen message matching *criteria*.

    A message is marked seen only after it was handled, or when it is not
    readable.  One that raised, or for which *handle* returned None (not ours),
    stays unseen.
    """
    results: list[InboxResult] = []
    typ, data = conn.uid("SEARCH", "UNSEEN", *criteria)
    uids = data[0].split() if typ == "OK" and data and data[0] else []
    for uid in uids:
        typ, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
        if typ != "OK" or raw is None:
            log.warning("IMAP fetch of message %s failed; leaving it unseen.", uid)
            continue
        if not _is_readable(raw):
            log.warning("Mail %s has headers that no real mail has; ignored.", uid)
            conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
            continue
        db = session_factory()
        try:
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            result = handle(db, msg)
        except httpx.TransportError as exc:
            # Garmin unreachable: the rest would fail too.  Retry next poll.
            log.warning("Garmin reply page unreachable (%s); leaving mail unseen.", exc)
            db.rollback()
            break
        except GarminUnavailable as exc:
            # Go on: this may be about one token, and must not block later mail.
            log.warning("%s; leaving mail %s unseen.", exc, uid)
            db.rollback()
            continue
        except Exception:
            log.exception("Could not process mail %s; leaving it unseen.", uid)
            db.rollback()
            continue
        finally:
            db.close()
        if result is not None:
            results.append(result)
            conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
    return results


def _process_email_reply(
    db: Session, msg: email.message.Message, address: str
) -> InboxResult | None:
    """Record a Y/N reply from the email subscriber *address*; None for other senders."""
    # IMAP FROM is a substring match; require the exact sender.
    if email.utils.parseaddr(str(msg.get("From", "")))[1].lower() != address:
        return None
    if not (_only_from(msg, address) and sender_confirmed(msg, address)):
        log.warning(
            "Email from %s ignored: the mail provider did not confirm its sender.",
            address,
        )
        return InboxResult("ignored", address)
    saw = parse_reply(message_text(msg))
    if saw is None:
        log.info("Email from subscriber %s is not a Y/N reply; ignoring.", address)
        return InboxResult("message", address)
    record_observation(
        db,
        saw_aurora=saw,
        observed_at=_sent_at(msg),
        recipient=address,
        source=EMAIL_SOURCE,
        link="reply",
    )
    log.info("Email reply from %s recorded: saw_aurora=%s", address, saw)
    return InboxResult("observation", address, saw)


def poll_once(
    connect: Callable[[], imaplib.IMAP4] = _connect,
    session_factory: Callable[[], Session] = SessionLocal,
    resolve: Callable[[str], ReplyPage] | None = None,
) -> list[InboxResult]:
    """Process every unseen Garmin message and subscriber reply in IMAP_FOLDER once."""
    conn = connect()
    try:
        typ, _ = conn.select(settings.imap_folder)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"cannot select folder {settings.imap_folder!r}")
        results = _process_unseen(
            conn,
            session_factory,
            _GARMIN,
            lambda db, msg: process_message(db, msg, resolve),
        )
        db = session_factory()
        try:
            # Also who was alerted and then stopped or paused their alerts: the
            # reply to that alert is still an answer, for as long as one links.
            # Not a closed account's: it gets nothing, and gives nothing.
            barred = select(Recipient.id).where(Recipient.barred_at.is_not(None))
            addresses = [
                r
                for (r,) in db.query(Subscription.recipient)
                .filter(
                    Subscription.channel == "email",
                    or_(
                        Subscription.active.is_(True),
                        Subscription.last_alerted_at >= utcnow() - _REPLY_WINDOW,
                    ),
                    or_(
                        Subscription.recipient_id.is_(None),
                        Subscription.recipient_id.not_in(barred),
                    ),
                )
                .distinct()
            ]
        finally:
            db.close()
        for address in addresses:
            results += _process_unseen(
                conn,
                session_factory,
                ("FROM", f'"{address}"'),
                functools.partial(_process_email_reply, address=address),
            )
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    return results


def poll_job() -> None:
    """Scheduler entry point: poll once, logging (not raising) mailbox errors."""
    try:
        results = poll_once()
    except (imaplib.IMAP4.error, OSError) as exc:
        log.warning("IMAP poll failed: %s", exc)
        return
    if results:
        log.info("IMAP poll processed %d message(s).", len(results))
