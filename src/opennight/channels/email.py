"""
Email alert channel: plain SMTP, free with any mailbox (e.g. a Gmail app password).

The same compact alert line every channel gets goes out as the body of a short
email, with a link under it that stops the emails; ``Reply-To`` is the aurora
mailbox, so a Y/N reply lands where the IMAP poller (``inbox.py``) reads it and
becomes an ``Observation`` (``source="email_reply"``).  With no ``SMTP_HOST`` the
notifier is collect-only: ``send`` logs "would have sent" and returns None, like
the other channels.
"""

from __future__ import annotations

import email.policy
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import ClassVar

from sqlalchemy.orm import Session

from opennight.channels.base import NotifierError
from opennight.config import settings
from opennight.messages import format_stop_footer

log = logging.getLogger(__name__)

# Deliberately plain: one address, no display name, no quoting.  Whitespace and
# control characters are excluded, which also rules out header injection.
_ADDRESS = re.compile(r"[A-Za-z0-9._%+\-']+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")

# At the usual 78 characters a line, Python writes the long link of
# List-Unsubscribe as encoded words, which mail programs do not read as a link.
# SMTP allows 998.
_LONG_LINES = email.policy.default.clone(max_line_length=998)


def normalize_address(value: str) -> str:
    """Lower-cased email address, or ValueError."""
    cleaned = (value or "").strip().lower()
    if not _ADDRESS.fullmatch(cleaned):
        raise ValueError(
            "Email recipient must be a plain address like name@example.com."
        )
    return cleaned


class EmailNotifier:
    """SMTP email: the free channel (SMS costs money per text)."""

    channel: ClassVar[str] = "email"

    @staticmethod
    def normalize(recipient: str) -> str:
        return normalize_address(recipient)

    def register_recipient(self, db: Session, recipient: str) -> str:
        return recipient

    @property
    def enabled(self) -> bool:
        return settings.email_enabled

    def _connect(self) -> smtplib.SMTP:
        timeout = settings.smtp_timeout_seconds
        # Without a context smtplib accepts any certificate.
        context = ssl.create_default_context()
        if settings.smtp_port == 465:
            return smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=timeout, context=context
            )
        conn = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout)
        conn.starttls(context=context)
        return conn

    def send(
        self, recipient: str, subject: str, body: str, stop_url: str | None = None
    ) -> str | None:
        if not self.enabled:
            log.info(
                "Email not configured – collect-only. Would have sent to %s: %s",
                recipient,
                body,
            )
            return None
        sender = settings.smtp_from or settings.smtp_user
        msg = EmailMessage(policy=_LONG_LINES)
        msg["From"] = sender
        msg["To"] = recipient
        msg["Reply-To"] = sender
        msg["Subject"] = subject
        # SMTP_FROM may carry a name ("OpenNight <a@b.net>"): the id's domain is the address's.
        msg["Message-ID"] = make_msgid(
            domain=parseaddr(sender)[1].rpartition("@")[2] or None
        )
        if stop_url:
            # RFC 8058: the mail program's own "unsubscribe" button POSTs here.
            msg["List-Unsubscribe"] = f"<{stop_url}>"
            msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
            # Opening the link sends no token: it is after the #.  The POST of the
            # button has it in the path, so in an access log: it can only stop alerts.
            body += format_stop_footer(
                stop_url.replace("/api/member/unsubscribe/", "/account#stop=")
            )
        msg.set_content(body)
        try:
            with self._connect() as conn:
                conn.login(settings.smtp_user, settings.smtp_password)
                conn.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifierError(f"SMTP send failed: {exc}") from exc
        return msg["Message-ID"]
