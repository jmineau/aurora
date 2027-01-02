"""
The SMS channel, through Twilio: its notifier, the client, carrier keywords and the webhook check.

The client is created lazily on first use so the server starts even if
Twilio credentials haven't been validated yet.  With no Twilio credentials
configured (collect-only mode), sends are logged instead of delivered.
"""

import logging
import re
from typing import ClassVar

from sqlalchemy.orm import Session
from twilio.http.http_client import TwilioHttpClient
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from opennight.config import E164, settings

log = logging.getLogger(__name__)

# Carrier/Twilio keywords, matched against the whole message (case-insensitive).
# Twilio also enforces STOP itself and blocks sends to a stopped number; acting
# on them here keeps our subscription records honest.
OPT_OUT_KEYWORDS = frozenset(
    {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
)
OPT_IN_KEYWORDS = frozenset({"START", "UNSTOP"})
# "YES" is also an opt-in keyword, but it is our "saw it" reply too: it only
# resubscribes a number whose subscriptions are all stopped (see json_api.sms_inbound).
AMBIGUOUS_OPT_IN = "YES"
HELP_KEYWORDS = frozenset({"HELP", "INFO"})


def sms_keyword(body: str | None) -> str | None:
    """Classify a carrier keyword: "stop", "start", "yes", "help", or None."""
    word = (body or "").strip().strip(".!").upper()
    if word in OPT_OUT_KEYWORDS:
        return "stop"
    if word in OPT_IN_KEYWORDS:
        return "start"
    if word == AMBIGUOUS_OPT_IN:
        return "yes"
    if word in HELP_KEYWORDS:
        return "help"
    return None


_client: Client | None = None


def _get_client() -> Client:
    global _client
    if _client is None:
        _client = Client(
            settings.twilio_account_sid,
            settings.twilio_auth_token,
            # Twilio's default has no timeout, and the check cycle waits for the send.
            http_client=TwilioHttpClient(timeout=20),
        )
    return _client


def send_sms(to: str, message: str) -> str | None:
    """
    Send an SMS via Twilio and return the Twilio message SID.

    Returns None without sending when Twilio isn't configured (collect-only).
    """
    if not settings.sms_enabled:
        log.info("SMS disabled (collect-only); not sending to %s:\n%s", to, message)
        return None
    client = _get_client()
    msg = client.messages.create(
        body=message,
        # As sms_enabled read it: the setting may have spaces or hyphens.
        from_=TwilioSmsNotifier.normalize(settings.twilio_from_number),
        to=to,
    )
    return msg.sid


def validate_twilio_signature(url: str, params: dict, signature: str) -> bool:
    """
    Verify an inbound webhook really came from Twilio.

    *url* is the full public URL Twilio POSTed to, *params* the form fields, and
    *signature* the ``X-Twilio-Signature`` header.  Returns True unchecked when
    validation is switched off (``TWILIO_VALIDATE_SIGNATURE=false``, for local
    testing).  Without Twilio configured nothing can be genuine, so all is refused.
    """
    if not settings.twilio_validate_signature:
        return True
    if not settings.sms_enabled:  # an empty token would make signatures forgeable
        return False
    validator = RequestValidator(settings.twilio_auth_token)
    return validator.validate(url, params, signature or "")


class TwilioSmsNotifier:
    """Twilio SMS: the everyday channel.  Wraps ``send_sms``."""

    channel: ClassVar[str] = "sms"

    @staticmethod
    def normalize(recipient: str) -> str:
        cleaned = re.sub(r"[\s\-]", "", recipient or "")
        if not E164.fullmatch(cleaned):
            raise ValueError(
                "Phone must be in E.164 format (e.g. +12125551234 or +447911123456)."
            )
        return cleaned

    def register_recipient(self, db: Session, recipient: str) -> str:
        return recipient

    @property
    def enabled(self) -> bool:
        return settings.sms_enabled

    def send(
        self, recipient: str, subject: str, body: str, stop_url: str | None = None
    ) -> str | None:
        # SMS has no subject line; the body already carries the headline.
        return send_sms(recipient, body)
