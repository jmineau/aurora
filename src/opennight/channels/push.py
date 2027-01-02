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
import re
from collections.abc import Callable
from typing import ClassVar

import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pywebpush import webpush
from sqlalchemy.exc import SQLAlchemyError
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


# The only form taken: https, a host of plain letters, no user name, no port
# but 443, and a path without a backslash, a space or a control character.
# Two programs can read an odd address differently (the HTTP client took
# "https://192.168.8.1\.push.apple.com/" to 192.168.8.1), so an odd one is
# refused before anyone looks at its host.
_ENDPOINT = re.compile(r"https://([a-z0-9][a-z0-9.-]*)(?::443)?(?:/[!-\[\]-~]*)?")


def is_push_service(endpoint: str) -> bool:
    """Whether *endpoint* is a plain https address at one of the browsers' push services."""
    plain = _ENDPOINT.fullmatch(endpoint)
    if plain is None:
        return False
    host = plain[1]
    return any(
        host == h or (h.startswith(".") and host.endswith(h)) for h in _PUSH_HOSTS
    )


def are_device_keys(p256dh: str, auth: str) -> bool:
    """
    Whether the two are what a browser gives with its address.

    A point on the P-256 curve in 65 bytes and 16 bytes, each as base64url.
    Anything else would be stored, fail at every alert and never be "gone".
    """
    try:
        point, secret = _unb64(p256dh), _unb64(auth)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError:
        return False
    return len(point) == 65 and len(secret) == 16


def _session() -> requests.Session:
    """
    Return an HTTP session that follows no redirect.

    A push service has no reason to send one, and following it would POST the
    message to whatever address the answer names.
    """
    session = requests.Session()
    session.max_redirects = 0
    return session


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
        http: Callable[[], requests.Session] = _session,
    ) -> None:
        # Tests inject a fake *post* and an in-memory session.
        self.post = post
        self._session_factory = session_factory
        self._http = http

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
        gone and not tried again, and so is one whose address is not a push
        service's: the check at registration is not trusted for a row that was
        stored before it, or by hand.
        """
        failed = []
        with self._session_factory() as db, self._http() as http:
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
                if not is_push_service(device.endpoint):
                    device.gone_at = utcnow()
                    failed.append(f"{device.label or 'device'}: not a push service")
                    continue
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
                        requests_session=http,
                    )
                except Exception as exc:
                    if getattr(exc, "status_code", None) in (404, 410):
                        device.gone_at = utcnow()
                    failed.append(f"{device.label or 'device'}: {_reason(exc)}")
                else:
                    device.last_sent_at = utcnow()
                    took += 1
            # Nothing was written until here: no write lock during the sends.
            try:
                db.commit()
            except SQLAlchemyError:
                # What the push services did stands: a phone may show the
                # notification already, and its key must reach the alert.
                db.rollback()
                log.exception("Could not note which devices took a notification.")
        if failed:
            log.warning("Notification not taken for %s.", "; ".join(failed))
        if not took:
            raise NotifierError(
                "No device took the notification: " + "; ".join(failed)
                if failed
                else "The member has no device to notify."
            )
        return took


def _unb64(text: str) -> bytes:
    """Decode base64url, with or without its padding; ValueError for anything else."""
    text = text.rstrip("=")
    return base64.b64decode(
        text + "=" * (-len(text) % 4), altchars=b"-_", validate=True
    )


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
