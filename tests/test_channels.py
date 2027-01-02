"""
Notifier interface.

Registry dispatch, SMS recipient validation, deliver() failure reporting, and the
check-loop call site.  InReachNotifier's HTTP flow is in test_inreach.py.
"""

import httpx
import pytest

from opennight import channels
from opennight.config import Settings

TOKEN = "Zx9_kQ2-ab7LmN4pR8sT1uV"  # synthetic reply-link token


# ── Registry / dispatch ───────────────────────────────────────────────────────


class TestRegistry:
    def test_channels(self):
        assert channels.CHANNELS == ("sms", "inreach", "email", "push")
        assert channels.DEFAULT_CHANNEL == "sms"

    def test_get_notifier_dispatches_by_channel(self):
        assert isinstance(channels.get_notifier("sms"), channels.TwilioSmsNotifier)
        assert isinstance(channels.get_notifier("inreach"), channels.InReachNotifier)
        assert channels.get_notifier("sms") is channels.get_notifier("sms")

    def test_unknown_channel(self):
        with pytest.raises(ValueError, match="Unknown channel"):
            channels.get_notifier("pigeon")

    def test_enabled_channels_collect_only_by_default(self):
        # conftest stubs Twilio creds but sets no INREACH_REPLY_ADDRESS.
        assert channels.enabled_channels() == {
            "sms": True,
            "inreach": False,
            "email": False,
            "push": False,
        }

    def test_sms_send_wraps_send_sms(self, monkeypatch):
        sent = []
        monkeypatch.setattr(
            channels.sms, "send_sms", lambda to, msg: sent.append((to, msg)) or "SM1"
        )
        assert (
            channels.get_notifier("sms").send("+15551234567", "subj", "body") == "SM1"
        )
        assert sent == [("+15551234567", "body")]


class TestSmsRecipient:
    @pytest.mark.parametrize("raw", ["+1 555-123-4567", "+447911123456"])
    def test_e164(self, raw):
        assert channels.normalize_recipient("sms", raw).startswith("+")

    @pytest.mark.parametrize("raw", ["5551234567", "+0123", "hello"])
    def test_bad_phone(self, raw):
        with pytest.raises(ValueError, match="E.164"):
            channels.normalize_recipient("sms", raw)


# ── deliver(): failure reporting + ntfy fallback ──────────────────────────────


class _Boom:
    channel = "boom"
    enabled = True

    def send(self, recipient, subject, body, stop_url=None):
        raise channels.NotifierError("Garmin returned HTTP 500")


class TestDeliver:
    def test_success(self, monkeypatch):
        monkeypatch.setattr(channels.sms, "send_sms", lambda to, msg: "SM9")
        d = channels.deliver("sms", "+15551234567", "s", "b")
        assert d == channels.Delivery(ok=True, message_id="SM9")

    def test_failure_logs_error_and_posts_ntfy(self, monkeypatch, caplog):
        monkeypatch.setitem(channels._REGISTRY, "inreach", _Boom())
        monkeypatch.setattr(
            channels,
            "settings",
            Settings(_env_file=None, ntfy_url="https://ntfy.test/secret"),
        )
        posts = []
        monkeypatch.setattr(
            channels.httpx,
            "post",
            lambda url, content, timeout: posts.append((url, content)),
        )
        d = channels.deliver("inreach", TOKEN, "s", "b")
        assert d.ok is False and "HTTP 500" in d.error
        assert any(r.levelname == "ERROR" for r in caplog.records)
        assert len(posts) == 1
        url, content = posts[0]
        assert url == "https://ntfy.test/secret"
        line = content.decode()
        assert "\n" not in line and "inreach" in line
        assert TOKEN not in line and TOKEN[-4:] in line  # TOKEN masked

    @pytest.mark.parametrize(
        ("recipient", "error"),
        [
            (
                "jane.doe@example.org",
                "SMTP send failed: {'jane.doe@example.org': (550, b'No such user')}",
            ),
            (TOKEN, f"No inReach conversation {TOKEN!r}; pair the device first."),
        ],
    )
    def test_a_failure_masks_a_recipient_named_in_the_error(
        self, monkeypatch, caplog, recipient, error
    ):
        def _refused(*args):
            raise channels.NotifierError(error)

        monkeypatch.setattr(channels.get_notifier("email"), "send", _refused)
        lines = []
        monkeypatch.setattr(channels, "notify_failure", lines.append)
        who = channels.mask_recipient(recipient)
        # What the alert log keeps of the failure.
        delivery = channels.deliver("email", recipient, "s", "b")
        assert delivery.error == error.replace(recipient, who)
        (line,) = lines
        assert recipient not in line
        assert line.count(who) == 2
        # The server log has the traceback, and no more of the recipient.
        assert "Traceback" in caplog.text and "NotifierError" in caplog.text
        assert recipient not in caplog.text and who in caplog.text

    def test_a_delivery_says_what_became_of_it(self):
        assert channels.Delivery(ok=True, message_id="SM9").status == "sent"
        assert channels.Delivery(ok=True).status == "collected"
        assert channels.Delivery(ok=False, error="boom").status == "failed"

    def test_a_failure_that_is_not_the_alerts_is_logged_and_not_posted(
        self, monkeypatch, caplog
    ):
        """The notification beside a mail that went (cycle._send_alert)."""
        monkeypatch.setitem(channels._REGISTRY, "boom", _Boom())
        lines = []
        monkeypatch.setattr(channels, "notify_failure", lines.append)
        delivery = channels.deliver("boom", "+15551234567", "s", "b", notice=False)
        assert (delivery.ok, lines) == (False, [])
        assert "Garmin returned HTTP 500" in caplog.text

    def test_failure_without_ntfy_posts_nothing(self, monkeypatch):
        monkeypatch.setitem(channels._REGISTRY, "inreach", _Boom())
        monkeypatch.setattr(channels, "settings", Settings(_env_file=None))
        monkeypatch.setattr(
            channels.httpx, "post", lambda *a, **k: pytest.fail("no ntfy")
        )
        assert channels.deliver("inreach", TOKEN, "s", "b").ok is False

    def test_ntfy_error_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(
            channels,
            "settings",
            Settings(_env_file=None, ntfy_url="https://ntfy.test/x"),
        )

        def _raise(*a, **k):
            raise httpx.ConnectError("down")

        monkeypatch.setattr(channels.httpx, "post", _raise)
        channels.notify_failure("x")  # does not raise


# ── The check-loop call site ──────────────────────────────────────────────────


class _Recorder:
    enabled = True

    def __init__(self):
        self.sent = []

    def send(self, recipient, subject, body, stop_url=None):
        self.sent.append((recipient, subject, body))
        return "id-1"


async def test_send_alert_goes_through_channel_notifier(monkeypatch):
    from opennight import cycle
    from opennight.db import Subscription

    rec = _Recorder()
    monkeypatch.setitem(channels._REGISTRY, "inreach", rec)
    sub = Subscription(
        channel="inreach",
        recipient=TOKEN,
        address="Algonquin Park",
        lat=45.8,
        lon=-78.4,
    )
    d = {
        "lat": 45.8,
        "visibility_score": 72.0,
        "calibrated": True,
        "kp_index": 6.3,
        "aurora_elevation_deg": 15.0,
        "cloud_cover_pct": 5.0,
        "moon_altitude_deg": -3.0,
        "moon_illumination": 0.4,
        "checked_at": "2026-11-06T06:10:00+00:00",
    }
    delivery = await cycle._send_alert(sub, d)
    assert delivery.ok and delivery.message_id == "id-1"
    ((recipient, subject, body),) = rec.sent
    assert recipient == TOKEN and subject == "Aurora alert"
    # Nov 6 2026 is after the DST change: Algonquin is on EST.
    assert body.startswith("OpenNight aurora alert, Algonquin Park: 72% chance. Kp 6.3")
    assert "01:10 EST" in body and body.endswith("Reply Y or N")
    assert len(body) <= 160 and body.isascii()


async def test_sms_gets_the_same_compact_body(monkeypatch):
    from opennight import cycle
    from opennight.db import Subscription

    rec = _Recorder()
    monkeypatch.setitem(channels._REGISTRY, "sms", rec)
    sub = Subscription(
        channel="sms", recipient="+15551234567", address="N Utah", lat=41.7, lon=-111.8
    )
    d = {
        "visibility_score": 50.0,
        "calibrated": False,
        "kp_index": 5.0,
        "cloud_cover_pct": 10.0,
        "checked_at": "2026-11-06T08:10:00+00:00",
    }
    await cycle._send_alert(sub, d)
    ((_, _, body),) = rec.sent
    assert (
        body
        == "OpenNight aurora alert, N Utah: score 50/100. Kp 5.0, cloud 10%. 01:10 MST. Saw it? Reply Y or N"
    )


async def test_an_alert_to_drive_names_home_by_its_nickname(monkeypatch):
    from types import SimpleNamespace as Made

    from opennight import cycle, reach
    from opennight.db import Subscription

    rec = _Recorder()
    monkeypatch.setitem(channels._REGISTRY, "sms", rec)
    monkeypatch.setattr(reach, "site_label", lambda pick: "Snowville")
    d = {
        "visibility_score": 50.0,
        "calibrated": False,
        "kp_index": 5.0,
        "cloud_cover_pct": 10.0,
        "checked_at": "2026-11-06T08:10:00+00:00",
    }
    pick = Made(
        site=Made(lat=41.96, lon=-112.7),
        result=Made(to_dict=lambda: d),
        drive_minutes=80.0,
        road=None,
    )
    sub = Subscription(
        channel="sms",
        recipient="+15551234567",
        address="12 Long Road, Logan",
        nickname="Cabin",
        lat=41.7,
        lon=-111.8,
    )
    await cycle._send_alert(sub, d, pick)
    ((_, _, body),) = rec.sent
    assert "Snowville" in body and ". Cabin " in body and "Long Road" not in body


async def test_failed_send_still_logs_snapshot_and_starts_cooldown(
    memory_db, monkeypatch
):
    """A failed inReach send must not be retried every cycle (each costs money)."""
    from opennight import cycle
    from opennight.db import AlertLog, Subscription
    from tests.test_check_cycle import FakeResult

    sub = Subscription(
        channel="inreach",
        recipient=TOKEN,
        address="x",
        lat=45.8,
        lon=-78.4,
        threshold=10.0,
        elevation_m=1,
        horizon_deg=1,
        bortle=2,
    )
    memory_db.add(sub)
    memory_db.commit()

    async def _check(*a, **k):
        return FakeResult(90.0)

    attempts = []

    async def _fail(s, d, pick=None, seen_km=None, stop_url=None, notify=False):
        attempts.append(s.recipient)
        return channels.Delivery(ok=False, error="boom")

    monkeypatch.setattr(cycle.checker, "check", _check)
    monkeypatch.setattr(cycle, "_send_alert", _fail)

    def _db():
        yield memory_db

    monkeypatch.setattr(cycle, "get_db", _db)
    monkeypatch.setattr(memory_db, "close", lambda: None)

    await cycle.check_all_subscriptions()
    await cycle.check_all_subscriptions()  # second cycle: on cooldown, no new attempt

    assert attempts == [TOKEN]
    memory_db.refresh(sub)
    assert sub.last_alerted_at is not None
    logs = memory_db.query(AlertLog).all()
    # Not "alerted": a Y/N reply must not link to an alert that never arrived.
    assert [r.alerted for r in logs] == [False, False]
