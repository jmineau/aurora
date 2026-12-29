"""
Tests for optional Twilio config (collect-only mode) and the SMS wrapper.

No HTTP calls are made: the one test that sends stops at ``requests``.
"""

import pytest
import requests
from pydantic import ValidationError

from opennight import channels
from opennight.channels import sms
from opennight.config import Settings

TWILIO_VARS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER")


@pytest.fixture
def no_twilio_env(monkeypatch):
    """Remove the conftest Twilio stubs so Settings sees no credentials."""
    for var in TWILIO_VARS:
        monkeypatch.delenv(var, raising=False)


def test_no_twilio_is_collect_only(no_twilio_env):
    s = Settings(_env_file=None)
    assert s.sms_enabled is False


def test_full_twilio_enables_sms(no_twilio_env):
    s = Settings(
        _env_file=None,
        twilio_account_sid="ACtest",
        twilio_auth_token="token",
        twilio_from_number="+10000000000",
    )
    assert s.sms_enabled is True


def test_signatures_are_checked_unless_switched_off(no_twilio_env, monkeypatch):
    monkeypatch.delenv("TWILIO_VALIDATE_SIGNATURE")
    s = Settings(_env_file=None)
    assert s.twilio_validate_signature is True
    # Without Twilio nothing is genuine, not even a signature made with an empty key.
    monkeypatch.setattr(sms, "settings", s)
    url, form = "http://x/sms/inbound", {"From": "a@example.com", "Body": "Y"}
    forged = sms.RequestValidator("").compute_signature(url, form)
    assert sms.validate_twilio_signature(url, form, "") is False
    assert sms.validate_twilio_signature(url, form, forged) is False


def test_partial_twilio_is_rejected(no_twilio_env):
    with pytest.raises(ValidationError, match="TWILIO_"):
        Settings(_env_file=None, twilio_account_sid="ACtest")


def test_send_sms_disabled_does_not_touch_twilio(no_twilio_env, monkeypatch):
    monkeypatch.setattr(sms, "settings", Settings(_env_file=None))

    def _fail():
        raise AssertionError("Twilio client must not be created in collect-only mode")

    monkeypatch.setattr(sms, "_get_client", _fail)
    assert sms.send_sms("+10000000000", "test") is None


def test_a_twilio_that_never_answers_is_a_failed_send(monkeypatch):
    # The check cycle waits for the send: without a timeout it would never end.
    timeouts = []

    def _stalled(self, request, *, timeout, **kwargs):
        timeouts.append(timeout)
        raise requests.ReadTimeout("no answer")

    monkeypatch.setattr(requests.Session, "send", _stalled)
    monkeypatch.setattr(sms, "_client", None)
    assert channels.deliver("sms", "+15551234567", "s", "b").ok is False
    assert timeouts == [20]
