"""
Notifications from the site (web push): free, and on the phone's lock screen.

A member turns them on from the member page, on each phone or browser.  The
browser's push service (Google's, Apple's, Mozilla's, Microsoft's) gives the
page an address and two keys for that device, which ``PushDevice`` keeps; an
alert is encrypted to each device and signed with this server's own key pair
(VAPID; ``opennight push-keys`` prints one).  The recipient is the member's
email address: a member is an email ``Recipient`` with any number of devices.

The push service answers only that it took the message.  Whether the phone
showed it comes back from the page's service worker (``static/sw.js``), with
the one-time key each alert carries; the same key answers the alert
(member.py).  ``send`` returns that key as the message id.

Without the ``VAPID_*`` settings the notifier is collect-only, like the other
channels, and the member page offers no notifications.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
from collections.abc import Callable
from typing import ClassVar
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pywebpush import webpush
from sqlalchemy.orm import Session

from opennight.channels.base import NotifierError
from opennight.channels.email import EmailNotifier, normalize_address
from opennight.config import settings
from opennight.db import PushDevice, Recipient, SessionLocal, new_token, utcnow

log = logging.getLogger(__name__)

# An alert is about the sky now: a phone that was off gets it for this long.
_TTL_S = 2 * 3600
_TIMEOUT_S = 10.0
# The push services of Chrome and other Chromium browsers, Safari, Firefox and
# Edge.  This server POSTs to whatever address a device registers, so an address
# anywhere else is refused: it could name a machine on the host's own network.
_PUSH_HOSTS = (
    "fcm.googleapis.com",
    ".push.apple.com",
    ".push.services.mozilla.com",
    ".notify.windows.com",
)


def is_push_service(endpoint: str) -> bool:
    """Whether *endpoint* is an https address at one of the browsers' push services."""
    try:
        url = urlsplit(endpoint)
        host = url.hostname or ""
        default_port = url.port in (None, 443)
    except ValueError:
        return False
    return (
        url.scheme == "https"
        and default_port
        and any(
            host == h or (h.startswith(".") and host.endswith(h)) for h in _PUSH_HOSTS
        )
    )


def _reason(exc: Exception) -> str:
    """Why a push failed, without the device's address (a network error names it)."""
    response = getattr(exc, "response", None)
    if response is None:
        return type(exc).__name__
    return f"HTTP {response.status_code} {response.text[:100]}".strip()


class PushNotifier:
    """Web push: the recipient is the member's email address."""

    channel: ClassVar[str] = "push"

    def __init__(
        self,
        post: Callable[..., object] = webpush,
        session_factory: Callable[[], Session] = SessionLocal,
    ) -> None:
        # Tests inject a fake *post* and an in-memory session.
        self.post = post
        self._session_factory = session_factory

    @staticmethod
    def normalize(recipient: str) -> str:
        return normalize_address(recipient)

    def register_recipient(self, db: Session, recipient: str) -> str:
        # Not a kind of subscription: a device is added to a member's places.
        raise ValueError(
            "Notifications are turned on from the My sky page, on the phone itself."
        )

    @property
    def enabled(self) -> bool:
        return settings.push_enabled

    def send(
        self, recipient: str, subject: str, body: str, stop_url: str | None = None
    ) -> str | None:
        """Notify the member's devices of an alert; return the one-time key it carried."""
        if not self.enabled:
            log.info(
                "Notifications not configured – collect-only. Would have shown: %s",
                body,
            )
            return None
        key = new_token()
        self.push(recipient, {"title": subject, "body": body, "key": key})
        return key

    def push(self, recipient: str, payload: dict) -> int:
        """
        Send *payload* to each live device of the member at *recipient*.

        Returns how many push services took it, and raises ``NotifierError``
        when none did.  A device whose service answers 404 or 410 is marked
        gone and not tried again.
        """
        failed = []
        with self._session_factory() as db:
            devices = (
                db.query(PushDevice)
                .join(Recipient, PushDevice.recipient_id == Recipient.id)
                .filter(
                    Recipient.channel == EmailNotifier.channel,
                    Recipient.address == recipient,
                    PushDevice.gone_at.is_(None),
                )
                .order_by(PushDevice.id)
                .all()
            )
            took = 0
            for device in devices:
                try:
                    self.post(
                        subscription_info={
                            "endpoint": device.endpoint,
                            "keys": {"p256dh": device.p256dh, "auth": device.auth},
                        },
                        data=json.dumps(payload),
                        vapid_private_key=settings.vapid_private_key,
                        # A new dict each time: the library adds to it.
                        vapid_claims={"sub": settings.vapid_subject},
                        ttl=_TTL_S,
                        # So that a sleeping phone shows it now.
                        headers={"Urgency": "high"},
                        timeout=_TIMEOUT_S,
                    )
                except Exception as exc:
                    if getattr(exc, "status_code", None) in (404, 410):
                        device.gone_at = utcnow()
                    failed.append(f"{device.label or 'device'}: {_reason(exc)}")
                else:
                    device.last_sent_at = utcnow()
                    took += 1
            # Nothing was written until here: no write lock during the sends.
            db.commit()
        if failed:
            log.warning("Notification not taken for %s.", "; ".join(failed))
        if not took:
            raise NotifierError(
                "No device took the notification: " + "; ".join(failed)
                if failed
                else "The member has no device to notify."
            )
        return took


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def main(argv: list[str] | None = None) -> None:
    """Print a new key pair as two lines for ``.env`` (``opennight push-keys``)."""
    argparse.ArgumentParser(
        prog="opennight push-keys",
        description="Print a new key pair for notifications from the site, as the "
        "VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY lines of .env. Keep the private "
        "one secret, and keep the pair: phones that turned notifications on "
        "under another pair get none until they turn them on again.",
    ).parse_args(argv)
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    public = key.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    print(f"VAPID_PRIVATE_KEY={_b64(private)}")
    print(f"VAPID_PUBLIC_KEY={_b64(public)}")
