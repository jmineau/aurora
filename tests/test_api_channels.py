"""
API surface for channels.

/subscribe validation, /pairings, /health, and the SMS webhook's carrier keywords
(STOP/START/HELP) alongside Y/N replies.
"""

import pytest

from opennight import channels
from opennight.channels import inreach
from opennight.config import Settings
from opennight.db import InReachConversation, Observation, Subscription, utcnow

from .garmin_fake import (
    BASE,
    CONV,
    GUID2,
    OTHER_CONV,
    OTHER_GUID,
    OTHER_TOKEN,
    TOKEN1,
    TOKEN2,
    FakeGarmin,
    message_page,
)

TOKEN = TOKEN1
KEY = CONV["ConversationId"]
LOC = ["41.7,-111.8"]  # "lat,lon" skips geocoding (no network)


@pytest.fixture
def garmin(monkeypatch, memory_db):
    """Route the inReach notifier at a fake Garmin (pairing reads its page)."""
    g = FakeGarmin()
    monkeypatch.setattr(
        inreach, "settings", Settings(_env_file=None, inreach_base_url=BASE)
    )
    monkeypatch.setitem(
        channels._REGISTRY,
        "inreach",
        inreach.InReachNotifier(
            transport=g.transport(), session_factory=lambda: memory_db
        ),
    )
    return g


@pytest.mark.usefixtures("as_host")
class TestSubscribe:
    @pytest.mark.parametrize("place", ["-111.9,40.7", "95,200", "40.7,-190"])
    def test_coordinates_off_the_globe_are_refused(self, api, memory_db, place):
        body = {"phone": "+15551234567", "locations": [*LOC, place]}
        resp = api.post("/subscribe", json=body)
        assert resp.status_code == 422 and "latitude" in resp.json()["detail"]
        assert memory_db.query(Subscription).count() == 0

    def test_legacy_phone_body_defaults_to_sms(self, api):
        resp = api.post(
            "/subscribe", json={"phone": "+1 555-123-4567", "locations": LOC}
        )
        assert resp.status_code == 201, resp.text
        (sub,) = resp.json()
        assert sub["channel"] == "sms"
        assert sub["recipient"] == sub["phone"] == "+15551234567"

    def test_explicit_sms_recipient(self, api):
        resp = api.post(
            "/subscribe",
            json={"channel": "sms", "recipient": "+447911123456", "locations": LOC},
        )
        assert resp.status_code == 201
        assert resp.json()[0]["recipient"] == "+447911123456"

    def test_inreach_token_from_pasted_link_resolves_conversation(
        self, api, garmin, memory_db
    ):
        resp = api.post(
            "/subscribe",
            json={
                "channel": "InReach",
                "recipient": f"https://inreachlink.com/{TOKEN}",
                "locations": LOC,
            },
        )
        assert resp.status_code == 201, resp.text
        (sub,) = resp.json()
        assert (
            sub["channel"] == "inreach"
            and sub["recipient"] == KEY
            and sub["phone"] is None
        )
        assert len(garmin.gets) == 1
        assert api.get("/pairings").json() == []  # pairing finished

    def test_inreach_pending_pairing_needs_no_page_read(self, api, garmin, memory_db):
        page = inreach.parse_reply_page(message_page(GUID2), f"{BASE}/x")
        inreach.record_page(memory_db, page, TOKEN2)
        memory_db.commit()
        resp = api.post(
            "/subscribe",
            json={"channel": "inreach", "recipient": TOKEN2, "locations": LOC},
        )
        assert resp.status_code == 201 and resp.json()[0]["recipient"] == KEY
        assert garmin.gets == []

    def test_inreach_unresolvable_token_is_422(self, api, garmin):
        resp = api.post(
            "/subscribe",
            json={
                "channel": "inreach",
                "recipient": "Expired_token_000000",
                "locations": LOC,
            },
        )
        assert resp.status_code == 422
        assert "GET /pairings" in resp.text

    @pytest.mark.parametrize(
        "body",
        [
            {"phone": "5551234567"},
            {"channel": "sms", "recipient": "not a phone"},
            {"channel": "inreach", "recipient": "+15551234567"},
            {"channel": "inreach", "recipient": "1234"},
            {"channel": "inreach", "phone": "+15551234567"},
            {"channel": "pigeon", "recipient": "a@b.com"},
            {"channel": "email", "recipient": "not an address"},
            {"channel": "email", "phone": "+15551234567"},
            {"channel": "sms"},
            # Notifications are a member's devices, not a kind of subscription.
            {"channel": "push", "recipient": "a@b.com"},
        ],
    )
    def test_rejected(self, api, body):
        assert (
            api.post("/subscribe", json={**body, "locations": LOC}).status_code == 422
        )

    def test_email_subscribe_list_and_unsubscribe(self, api):
        resp = api.post(
            "/subscribe",
            json={
                "channel": "email",
                "recipient": "Friend@Example.com",
                "locations": LOC,
            },
        )
        assert resp.status_code == 201
        assert (
            resp.json()[0]["channel"] == "email"
            and resp.json()[0]["recipient"] == "friend@example.com"
        )
        assert resp.json()[0]["phone"] is None
        assert len(api.get("/subscriptions/friend@example.com").json()) == 1
        assert (
            len(api.get("/subscriptions/FRIEND@example.com").json()) == 1
        )  # case-insensitive
        assert api.delete("/unsubscribe/friend@example.com").status_code == 204
        assert api.get("/subscriptions/friend@example.com").json() == []

    def test_list_and_unsubscribe_by_token_or_key(self, api, garmin):
        api.post(
            "/subscribe",
            json={"channel": "inreach", "recipient": TOKEN, "locations": LOC},
        )
        assert len(api.get(f"/subscriptions/{TOKEN}").json()) == 1
        assert len(api.get(f"/subscriptions/{KEY}").json()) == 1
        assert (
            api.get(f"/subscriptions/{TOKEN.upper()}").json() == []
        )  # tokens are case-sensitive
        assert api.delete(f"/unsubscribe/{TOKEN}").status_code == 204
        assert api.get(f"/subscriptions/{KEY}").json() == []

    def test_list_by_phone_still_works(self, api):
        api.post("/subscribe", json={"phone": "+15551234567", "locations": LOC})
        assert len(api.get("/subscriptions/+15551234567").json()) == 1


@pytest.mark.usefixtures("as_host")
def test_pairings_lists_unsubscribed_conversations(api, garmin, memory_db):
    for token, guid, conv in (
        (TOKEN, "11111111-2222-4333-8444-000000000001", CONV),
        (OTHER_TOKEN, OTHER_GUID, OTHER_CONV),
    ):
        page = inreach.parse_reply_page(message_page(guid, conv), f"{BASE}/x")
        inreach.record_page(
            memory_db,
            page,
            token,
            sender="inReach message from James",
            last_message="hi",
        )
    memory_db.commit()
    api.post(
        "/subscribe", json={"channel": "inreach", "recipient": TOKEN, "locations": LOC}
    )
    (p,) = api.get("/pairings").json()
    assert p["conversation_key"] == OTHER_CONV["ConversationId"]
    assert p["token"] == OTHER_TOKEN and p["last_message"] == "hi"
    assert memory_db.query(InReachConversation).count() == 2


def test_a_large_body_is_refused_however_it_is_sent(api):
    body = b'{"location": "' + b"a" * 70_000 + b'"}'
    r = api.post("/subscribe", content=body)
    assert r.status_code == 413 and r.json() == {"detail": "That request is too large."}
    assert api.post("/subscribe", content=body[:60_000] + b'"}').status_code != 413


async def test_the_body_limit_counts_the_pieces_and_leaves_a_photo_alone():
    from fastapi import HTTPException

    from opennight.main import BodyLimit

    async def read_all(scope, receive, send):
        while (await receive())["more_body"]:
            pass

    async def send_100_kb(path):
        pieces = iter(
            {"type": "http.request", "body": b"a" * 1000, "more_body": i < 99}
            for i in range(100)
        )

        async def receive():
            return next(pieces)

        scope = {"type": "http", "method": "POST", "path": path}
        await BodyLimit(read_all)(scope, receive, None)

    # The upload reads its own body, with its own limit.
    await send_100_kb("/api/member/observations/1/photo")
    # Only that route: not whatever ends in the same word.
    for path in ("/subscribe", "/api/member/unsubscribe/photo"):
        with pytest.raises(HTTPException) as refused:
            await send_100_kb(path)
        assert refused.value.status_code == 413


async def test_a_large_body_does_not_cut_off_a_page():
    """A file answer reads the request on while it is sent (Starlette 1.11)."""
    import asyncio

    from opennight.main import app

    page = b""
    pieces = iter([{"type": "http.request", "body": b"a" * 70_000, "more_body": False}])

    async def receive():
        return next(pieces, None) or await asyncio.Event().wait()

    async def send(message):
        nonlocal page
        page += message.get("body", b"")

    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    await app(scope | {"query_string": b"", "root_path": ""}, receive, send)
    assert page.endswith(b"</html>\n")


@pytest.mark.usefixtures("as_host")
def test_a_rejected_body_is_not_sent_back(api):
    r = api.post("/subscribe", json={"phone": [{"secret": 1}] * 50})
    assert r.status_code == 422 and "secret" not in r.text
    assert all(set(e) == {"type", "loc", "msg"} for e in r.json()["detail"])
    # A bare NaN made FastAPI's own answer fail (a 500).
    r = api.post(
        "/subscribe",
        content=b'{"phone": NaN}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 422


def test_health_reports_channels(api):
    body = api.get("/health").json()
    assert body["channels"] == {
        "sms": True,
        "inreach": False,
        "email": False,
        "push": False,
    }
    assert body["mailbox_enabled"] is False
    assert body["ntfy_enabled"] is False


# ── SMS webhook ───────────────────────────────────────────────────────────────

PHONE = "+15551234567"


def _sms_subs(db, n=2, active=True):
    for i in range(n):
        db.add(
            Subscription(
                channel="sms",
                recipient=PHONE,
                address=f"site{i}",
                lat=41.7,
                lon=-111.8,
                active=active,
            )
        )
    db.commit()


def _inbound(api, body):
    return api.post("/sms/inbound", data={"From": PHONE, "Body": body})


class TestSmsInbound:
    @pytest.mark.parametrize(
        "word",
        [
            "STOP",
            "stop",
            "StopAll",
            "UNSUBSCRIBE",
            "cancel",
            "END",
            "quit.",
            "REVOKE",
            "optout",
        ],
    )
    def test_stop_deactivates_without_deleting(self, api, memory_db, word):
        _sms_subs(memory_db)
        resp = _inbound(api, word)
        assert resp.status_code == 200
        assert resp.text == "<Response></Response>"
        subs = memory_db.query(Subscription).all()
        assert len(subs) == 2 and not any(s.active for s in subs)
        assert memory_db.query(Observation).count() == 0

    @pytest.mark.parametrize("word", ["START", "unstop"])
    def test_start_reactivates(self, api, memory_db, word):
        _sms_subs(memory_db, active=False)
        assert _inbound(api, word).text == "<Response></Response>"
        assert all(s.active for s in memory_db.query(Subscription).all())

    def test_start_leaves_a_place_taken_off_the_member_page_off(self, api, memory_db):
        _sms_subs(memory_db, active=False)
        gone = memory_db.query(Subscription).filter_by(address="site1").one()
        gone.removed_at = utcnow()
        memory_db.commit()
        _inbound(api, "START")
        on = {s.address: s.active for s in memory_db.query(Subscription)}
        assert on == {"site0": True, "site1": False}

    def test_yes_resubscribes_only_when_all_stopped(self, api, memory_db):
        _sms_subs(memory_db, active=False)
        _inbound(api, "YES")
        assert all(s.active for s in memory_db.query(Subscription).all())
        assert memory_db.query(Observation).count() == 0

    def test_yes_while_subscribed_is_a_saw_it_label(self, api, memory_db):
        _sms_subs(memory_db)
        resp = _inbound(api, "Yes")
        assert "logged that you saw it" in resp.text
        obs = memory_db.query(Observation).one()
        assert obs.saw_aurora is True and obs.source == "sms_reply"
        assert obs.recipient == PHONE

    def test_help(self, api, memory_db):
        _sms_subs(memory_db)
        resp = _inbound(api, "help")
        assert all(s in resp.text for s in ("OpenNight", "STOP", "Reply Y/N"))
        assert memory_db.query(Observation).count() == 0

    def test_stop_inside_a_sentence_is_not_a_keyword(self, api, memory_db):
        _sms_subs(memory_db)
        _inbound(api, "no, please don't stop")
        assert all(s.active for s in memory_db.query(Subscription).all())
        assert memory_db.query(Observation).one().saw_aurora is False

    @pytest.mark.parametrize("body", ["Y", "No thanks", "who is this?", "help"])
    def test_a_number_without_subscriptions_gets_no_answer(self, api, memory_db, body):
        assert _inbound(api, body).text == "<Response></Response>"
        assert memory_db.query(Observation).count() == 0

    def test_unclassifiable(self, api, memory_db):
        _sms_subs(memory_db)
        assert "didn't catch" in _inbound(api, "maybe").text

    def test_replies_are_gsm7(self, api, memory_db):
        from opennight.messages import GSM7_BASIC

        _sms_subs(memory_db)
        for body in ("Y", "N", "help", "maybe"):
            text = _inbound(api, body).text
            assert all(c in GSM7_BASIC for c in text), body

    def test_only_twilio_signed_requests_are_accepted(
        self, api, memory_db, monkeypatch
    ):
        from twilio.request_validator import RequestValidator

        from opennight.config import settings

        _sms_subs(memory_db)
        monkeypatch.setattr(settings, "twilio_validate_signature", True)
        form = {"From": PHONE, "Body": "STOP"}
        assert api.post("/sms/inbound", data=form).status_code == 403  # unsigned
        bad = {"X-Twilio-Signature": "bm90IGEgc2lnbmF0dXJl"}
        assert api.post("/sms/inbound", data=form, headers=bad).status_code == 403
        assert all(s.active for s in memory_db.query(Subscription).all())

        url = "http://testserver/sms/inbound"
        sig = RequestValidator(settings.twilio_auth_token).compute_signature(url, form)
        good = {"X-Twilio-Signature": sig}
        assert api.post("/sms/inbound", data=form, headers=good).status_code == 200
        assert not any(s.active for s in memory_db.query(Subscription).all())
