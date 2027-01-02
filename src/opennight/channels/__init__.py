"""
Outbound delivery: one ``Notifier`` per channel behind a small registry.

This is the delivery seam (see AGENTS.md).  The check loop builds the alert
text once (``messages.format_alert``: the same compact line for every channel)
and calls ``deliver()`` with the subscription's channel; it never knows which
provider is behind it.  Each notifier (interface: ``base.Notifier``)
owns these things about its channel:

* ``normalize(recipient)`` + ``register_recipient(db, recipient)``: turn what
  ``/subscribe`` was given into the stored recipient (an E.164 phone for SMS;
  for inReach, a reply-link token resolved to its conversation key).
* ``send(recipient, subject, body, stop_url)``: deliver, returning a provider message id,
  or None in collect-only mode (no credentials for that channel), in which
  case the message is logged instead.

Adding a channel means writing one class with those members in its own module
(``sms.py``, ``inreach.py``, ``email.py``) and adding it to ``_REGISTRY``;
the call site, the ``Subscription`` model, ``/subscribe`` and ``/health`` pick it
up from there.  Only email uses ``stop_url``; email and ``push`` use ``subject``.

``push.py`` (notifications from the site) is the one channel no subscription
names: its devices belong to an email member, and the check loop sends an
alert for that member's place to them first and then as the email.

Failures: ``deliver()`` never raises.  It logs at ERROR and, if ``NTFY_URL`` is
set, POSTs a one-line notice there, so a broken channel is noticed without a
retry loop.  The log line, the notice and the ``Delivery`` it returns name the
recipient masked.

``inbox.py`` is the other direction: the mailbox that reads the replies.
"""

from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass

import httpx

from opennight.channels.base import Notifier, NotifierError
from opennight.channels.email import EmailNotifier
from opennight.channels.inreach import InReachNotifier, extract_token, normalize_token
from opennight.channels.push import PushNotifier
from opennight.channels.sms import TwilioSmsNotifier
from opennight.config import settings
from opennight.messages import NAME

__all__ = [
    "CHANNELS",
    "DEFAULT_CHANNEL",
    "Delivery",
    "EmailNotifier",
    "InReachNotifier",
    "Notifier",
    "NotifierError",
    "PushNotifier",
    "TwilioSmsNotifier",
    "deliver",
    "enabled_channels",
    "extract_token",
    "get_notifier",
    "mask_recipient",
    "normalize_recipient",
    "normalize_token",
    "notify_failure",
]

log = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────


def mask_recipient(recipient: str) -> str:
    """
    Last four characters only, for text that may leave this machine.

    inReach tokens and conversation ids let anyone message the device (and
    spend its allowance); phone numbers are personal.  ntfy topics are often
    public.  An email address keeps its first letter and its domain.
    """
    if not recipient:
        return "?"
    if "@" in recipient:
        local, _, domain = recipient.partition("@")
        return f"{local[:1]}...@{domain}"
    return "..." + recipient[-4:]


# ── Registry ──────────────────────────────────────────────────────────────────

_REGISTRY: dict[str, Notifier] = {
    n.channel: n
    for n in (TwilioSmsNotifier(), InReachNotifier(), EmailNotifier(), PushNotifier())
}
CHANNELS: tuple[str, ...] = tuple(_REGISTRY)
DEFAULT_CHANNEL = TwilioSmsNotifier.channel


def get_notifier(channel: str) -> Notifier:
    """Return the (shared) notifier for *channel*."""
    try:
        return _REGISTRY[channel]
    except KeyError:
        raise ValueError(
            f"Unknown channel {channel!r}; expected one of {', '.join(CHANNELS)}."
        ) from None


def normalize_recipient(channel: str, recipient: str) -> str:
    return get_notifier(channel).normalize(recipient)


def enabled_channels() -> dict[str, bool]:
    """{channel: really sends?} for /health.  False means collect-only; for "push", off."""
    return {ch: get_notifier(ch).enabled for ch in CHANNELS}


# ── Delivery with failure reporting ───────────────────────────────────────────


@dataclass(frozen=True)
class Delivery:
    """What became of one send.  *error* has the recipient masked."""

    ok: bool
    message_id: str | None = None
    error: str | None = None
    push_key: str | None = None
    """The one-time key of the notification that went with an email alert (cycle.py)."""

    @property
    def status(self) -> str:
        """``AlertLog.delivery_status``: "sent", "collected" (collect-only) or "failed"."""
        if not self.ok:
            return "failed"
        return "sent" if self.message_id else "collected"


def deliver(
    channel: str,
    recipient: str,
    subject: str,
    body: str,
    stop_url: str | None = None,
    *,
    notice: bool = True,
) -> Delivery:
    """
    Send through *channel*'s notifier.  Never raises; failures are reported.

    ``ok`` is True for a real send and for a collect-only log (message_id None).
    A POST to *stop_url* stops these alerts; the channel may offer it.
    *notice* off keeps a failure in the log and away from ``NTFY_URL``: for a
    send that is not the alert itself (the notification beside a mail that went).
    """
    notifier = get_notifier(channel)
    try:
        return Delivery(
            ok=True, message_id=notifier.send(recipient, subject, body, stop_url)
        )
    except Exception as exc:
        who = mask_recipient(recipient)
        # The provider's own text often names the recipient too, and the
        # traceback repeats that text.
        reason = str(exc).replace(recipient, who)
        log.error(
            "Alert via %s to %s failed: %s\n%s",
            channel,
            who,
            reason,
            "".join(traceback.format_exception(exc)).replace(recipient, who),
        )
        if notice:
            notify_failure(
                f"{NAME}: {channel} alert to {who} failed: {reason}. "
                "Check the server log."
            )
        return Delivery(ok=False, error=reason)


def notify_failure(line: str) -> None:
    """POST a one-line notice to NTFY_URL, if set.  Best effort, never raises."""
    if not settings.ntfy_url:
        return
    try:
        httpx.post(settings.ntfy_url, content=line.encode("utf-8"), timeout=10.0)
    except Exception as exc:
        log.error("ntfy failure notice could not be sent: %s", exc)
