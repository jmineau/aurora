"""
The member page: sign-in by a mailed link, and a member's own subscriptions.

No network and no mail: SMTP is the stub from the email tests.
"""

from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks

import aurora.main as main
from aurora import email_channel, member, public_api, reach
from aurora.config import Settings, settings
from aurora.db import Recipient, Subscription, recipient_for

from .test_email_channel import FakeSMTP

BASE = "https://aurora.example.net"
ME = "me@example.com"
OTHER = "other@example.com"
PHONE = "+15551234567"

# Every member route, read from the app so that a new one is covered too.
ROUTES = sorted(
    (method, r.path.replace("{subscription_id}", "1"))
    for r in main.app.routes
    if r.path == "/manage" or r.path.startswith("/api/member/")
    for method in r.methods - {"HEAD"}
)
GUARDED = [(m, p) for m, p in ROUTES if p not in ("/manage", "/api/member/link")]


@pytest.fixture
def on(monkeypatch):
    """The member page switched on, with the link limits forgotten."""
    monkeypatch.setattr(settings, "public_base_url", BASE)
    member.reset()
    yield
    member.reset()


@pytest.fixture
def smtp(monkeypatch):
    """Email that really "sends", into FakeSMTP.instances."""
    FakeSMTP.instances = []
    FakeSMTP.fail_login = False
    monkeypatch.setattr(email_channel.smtplib, "SMTP", FakeSMTP)
    for name, value in (
        ("smtp_host", "smtp.example.com"),
        ("smtp_user", "aurora@example.com"),
        ("smtp_password", "pw"),
    ):
        monkeypatch.setattr(settings, name, value)


@pytest.fixture
def people(memory_db):
    """Two email members and a phone, one place each: {address: (Recipient, Subscription)}."""
    out = {}
    for channel, address, place in (
        ("email", ME, "Logan, UT"),
        ("email", OTHER, "Bozeman, MT"),
        ("sms", PHONE, "Fairbanks, AK"),
    ):
        who = recipient_for(memory_db, channel, address)
        sub = Subscription(
            channel=channel,
            recipient=address,
            recipient_id=who.id,
            address=place,
            lat=41.7,
            lon=-111.8,
            threshold=30,
        )
        memory_db.add(sub)
        out[address] = (who, sub)
    memory_db.commit()
    return out


def bearer(who: Recipient) -> dict[str, str]:
    return {"Authorization": f"Bearer {who.manage_token}"}


def sent() -> list:
    return [msg for conn in FakeSMTP.instances for msg in conn.sent]


# ── Off unless PUBLIC_BASE_URL is set ─────────────────────────────────────────


def test_the_route_list_is_what_this_file_expects():
    assert ROUTES == [
        ("GET", "/api/member/me"),
        ("GET", "/manage"),
        ("PATCH", "/api/member/subscriptions/1"),
        ("POST", "/api/member/link"),
        ("POST", "/api/member/pause"),
        ("POST", "/api/member/token"),
    ]


@pytest.mark.parametrize("method,path", ROUTES)
def test_every_route_is_404_without_public_base_url(api, people, method, path):
    assert settings.public_base_url == ""
    r = api.request(
        method, path, headers=bearer(people[ME][0]), json={"email": ME, "active": True}
    )
    assert r.status_code == 404
    assert ME not in r.text


class TestSettings:
    def test_off_by_default_and_trailing_slash_is_dropped(self):
        assert Settings(_env_file=None).member_enabled is False
        s = Settings(_env_file=None, public_base_url=f" {BASE}/ ")
        assert s.member_enabled and s.public_base_url == BASE

    def test_needs_a_scheme(self):
        with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
            Settings(_env_file=None, public_base_url="aurora.example.net")


# ── Who may read and change what ──────────────────────────────────────────────


@pytest.mark.parametrize("method,path", GUARDED)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer not-a-token"},
        {"Authorization": "Basic YWRtaW46eA=="},
    ],
)
def test_a_wrong_or_missing_token_is_401(api, on, people, method, path, headers):
    r = api.request(method, path, headers=headers, json={"active": False})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.headers["cache-control"] == "no-store"
    assert ME not in r.text and "Logan" not in r.text
    assert all(sub.active for _, sub in people.values())


def test_a_token_in_the_query_or_path_is_not_accepted(api, on, people):
    token = people[ME][0].manage_token
    assert api.get(f"/api/member/me?token={token}").status_code == 401
    assert api.get(f"/manage/{token}").status_code == 404


def test_me_lists_only_my_own_subscriptions(api, on, people):
    who, sub = people[ME]
    r = api.get("/api/member/me", headers=bearer(who))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {
        "channel": "email",
        "address": ME,
        "subscriptions": [
            {
                "id": sub.id,
                "address": "Logan, UT",
                "threshold": 30.0,
                "max_drive_minutes": None,
                "active": True,
            }
        ],
    }
    assert (
        OTHER not in r.text
        and "Bozeman" not in r.text
        and who.manage_token not in r.text
    )


def test_a_member_cannot_change_another_recipients_subscription(
    api, on, people, memory_db
):
    theirs = people[OTHER][1]
    r = api.patch(
        f"/api/member/subscriptions/{theirs.id}",
        headers=bearer(people[ME][0]),
        json={"threshold": 99, "active": False, "max_drive_minutes": 60},
    )
    # The same answer as for an id that does not exist.
    assert r.status_code == 404
    assert (
        r.json()
        == api.patch(
            "/api/member/subscriptions/9999",
            headers=bearer(people[ME][0]),
            json={"active": False},
        ).json()
    )
    memory_db.refresh(theirs)
    assert (theirs.threshold, theirs.active, theirs.max_drive_minutes) == (
        30,
        True,
        None,
    )


def test_pause_turns_off_only_my_subscriptions(api, on, people, memory_db):
    r = api.post("/api/member/pause", headers=bearer(people[ME][0]))
    assert r.status_code == 200
    assert [s["active"] for s in r.json()["subscriptions"]] == [False]
    for address, (_, sub) in people.items():
        memory_db.refresh(sub)
        assert sub.active is (address != ME)


# ── Changing a subscription ───────────────────────────────────────────────────


def test_patch_changes_only_the_fields_that_are_sent(api, on, people, memory_db):
    who, sub = people[ME]
    url = f"/api/member/subscriptions/{sub.id}"

    r = api.patch(url, headers=bearer(who), json={"max_drive_minutes": 90})
    assert r.status_code == 200 and r.json()["max_drive_minutes"] == 90
    memory_db.refresh(sub)
    assert (sub.threshold, sub.active, sub.max_drive_minutes) == (30, True, 90)

    r = api.patch(url, headers=bearer(who), json={"threshold": 55.5, "active": False})
    assert r.json() == {
        "id": sub.id,
        "address": "Logan, UT",
        "threshold": 55.5,
        "max_drive_minutes": 90,
        "active": False,
    }

    # 0 and null both turn reach off, as on POST /subscribe.
    for off in (0, None):
        sub.max_drive_minutes = 90
        memory_db.commit()
        r = api.patch(url, headers=bearer(who), json={"max_drive_minutes": off})
        assert r.json()["max_drive_minutes"] is None
        memory_db.refresh(sub)
        assert sub.max_drive_minutes is None and sub.threshold == 55.5

    # Nothing but the three fields can be set.
    api.patch(
        url, headers=bearer(who), json={"recipient": OTHER, "recipient_id": 2, "lat": 0}
    )
    memory_db.refresh(sub)
    assert (sub.recipient, sub.recipient_id, sub.lat) == (ME, who.id, 41.7)


@pytest.mark.parametrize(
    "body",
    [
        {"threshold": 101},
        {"threshold": -1},
        {"threshold": None},
        {"active": None},
        {"max_drive_minutes": reach.MAX_DRIVE_MINUTES + 1},
        {"max_drive_minutes": -5},
    ],
)
def test_patch_refuses_values_the_check_cycle_cannot_use(
    api, on, people, memory_db, body
):
    who, sub = people[ME]
    r = api.patch(f"/api/member/subscriptions/{sub.id}", headers=bearer(who), json=body)
    assert r.status_code == 422
    memory_db.refresh(sub)
    assert (sub.threshold, sub.active, sub.max_drive_minutes) == (30, True, None)


# ── The token ─────────────────────────────────────────────────────────────────


def test_a_new_token_stops_the_old_link(api, on, people):
    who = people[ME][0]
    old = bearer(who)
    r = api.post("/api/member/token", headers=old)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    new = r.json()["token"]
    assert new != old["Authorization"].removeprefix("Bearer ") and len(new) >= 43
    assert api.get("/api/member/me", headers=old).status_code == 401
    assert (
        api.get("/api/member/me", headers={"Authorization": f"Bearer {new}"}).json()[
            "address"
        ]
        == ME
    )


# ── Asking for the link ───────────────────────────────────────────────────────


def ask(api, email):
    return api.post("/api/member/link", json={"email": email})


def test_the_link_request_answers_the_same_for_a_known_and_an_unknown_address(
    api, on, smtp, people
):
    known, unknown = ask(api, f"  {ME.upper()} "), ask(api, "stranger@example.com")
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"detail": member.LINK_ANSWER}
    assert known.headers["cache-control"] == unknown.headers["cache-control"]
    assert known.headers["content-length"] == unknown.headers["content-length"]

    # Only the address that already gets alerts is mailed, and it gets its own link.
    (msg,) = sent()
    assert msg["To"] == ME and msg["Subject"] == "Your aurora alerts sign-in link"
    link = f"{BASE}/manage#{people[ME][0].manage_token}"
    assert link in msg.get_content()
    assert people[OTHER][0].manage_token not in msg.get_content()


def test_the_link_is_mailed_at_most_once_an_hour_per_address(
    api, on, smtp, people, monkeypatch
):
    clock = [1000.0]
    # Only member's clock: time.monotonic itself is also the event loop's.
    monkeypatch.setattr(member, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert ask(api, ME).status_code == 202
    clock[0] += 3599
    assert ask(api, ME).json() == {"detail": member.LINK_ANSWER}
    assert len(sent()) == 1
    # Another member's hour is their own.
    ask(api, OTHER)
    assert [m["To"] for m in sent()] == [ME, OTHER]
    clock[0] += 2
    ask(api, ME)
    assert [m["To"] for m in sent()] == [ME, OTHER, ME]


def test_the_mail_is_sent_after_the_response(on, smtp, people, memory_db):
    """How long the answer takes must not say whether the address is known."""
    background = BackgroundTasks()
    out = member.request_link(member.LinkRequest(email=ME), background, memory_db)
    assert out.detail == member.LINK_ANSWER
    assert sent() == [] and len(background.tasks) == 1


def test_a_new_token_lets_the_new_link_be_mailed_within_the_hour(api, on, smtp, people):
    ask(api, ME)
    new = api.post("/api/member/token", headers=bearer(people[ME][0])).json()["token"]
    # The link mailed a moment ago is dead, so the hour must not block the new one.
    ask(api, ME)
    first, second = sent()
    assert f"#{new}" not in first.get_content() and f"#{new}" in second.get_content()


def test_the_server_wide_cap_stops_the_mail_not_the_answer(
    api, on, smtp, people, monkeypatch
):
    monkeypatch.setattr(member, "_link_budget", public_api.Budget(1, 1))
    assert ask(api, ME).status_code == ask(api, OTHER).status_code == 202
    assert [m["To"] for m in sent()] == [ME]


def test_only_an_email_recipient_can_be_mailed(api, on, smtp, people, memory_db):
    # A phone number is not an address, and an sms recipient that looks like one is not mailed.
    assert ask(api, PHONE).status_code == 422
    recipient_for(memory_db, "sms", "odd@example.com")
    memory_db.commit()
    assert ask(api, "odd@example.com").status_code == 202
    assert sent() == []


def test_without_smtp_the_link_is_neither_sent_nor_logged(api, on, people, caplog):
    assert settings.smtp_host == ""
    with caplog.at_level("DEBUG"):
        assert ask(api, ME).json() == {"detail": member.LINK_ANSWER}
    assert people[ME][0].manage_token not in caplog.text
    assert "SMTP is not configured" in caplog.text


def test_a_failed_send_is_logged_without_the_link(api, on, smtp, people, caplog):
    FakeSMTP.fail_login = True
    assert ask(api, ME).status_code == 202
    assert "Sign-in link to m...@example.com was not sent" in caplog.text
    assert people[ME][0].manage_token not in caplog.text
    # A mail that failed does not use up the address's hour.
    FakeSMTP.fail_login = False
    ask(api, ME)
    assert [m["To"] for m in sent()] == [ME]


# ── The page ──────────────────────────────────────────────────────────────────


def test_the_page_holds_no_data_and_sends_no_referrer(api, on, people):
    r = api.get("/manage")
    assert r.status_code == 200 and "/static/manage.js" in r.text
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-security-policy"] == public_api.CONTENT_SECURITY_POLICY
    assert r.headers["x-frame-options"] == "DENY"
    assert OTHER not in r.text and "Logan" not in r.text


def test_the_script_sends_the_token_in_a_header_and_can_forget_it(api):
    js = api.get("/static/manage.js").text
    assert "location.hash" in js and '"Bearer " + token' in js
    assert "localStorage.setItem(KEY" in js and "localStorage.removeItem(KEY)" in js
    # The token never goes into a URL or a cookie.
    assert "document.cookie" not in js and "?token" not in js
    # The drive limit the form offers, in hours, is the one the server accepts.
    assert f", {reach.MAX_DRIVE_MINUTES} / 60," in js


# ── Legacy POST /subscribe ────────────────────────────────────────────────────


def test_subscribe_gets_or_creates_the_recipient(api, on, memory_db):
    body = {"channel": "email", "recipient": ME, "locations": ["41.7,-111.8"]}
    first = api.post("/subscribe", json=body)
    second = api.post("/subscribe", json=body | {"locations": ["45.7,-111.0"]})
    assert first.status_code == second.status_code == 201
    api.post("/subscribe", json={"phone": PHONE, "locations": ["41.7,-111.8"]})

    assert [(r.channel, r.address) for r in memory_db.query(Recipient)] == [
        ("email", ME),
        ("sms", PHONE),
    ]
    who = memory_db.query(Recipient).filter_by(address=ME).one()
    places = api.get("/api/member/me", headers=bearer(who)).json()["subscriptions"]
    assert [p["address"] for p in places] == ["41.7,-111.8", "45.7,-111.0"]
    # The private API does not hand the token out.
    assert who.manage_token not in first.text + second.text


def test_subscribe_writes_nothing_when_a_place_is_not_found(
    api, memory_db, monkeypatch
):
    def geocode(address):
        # Nothing may be pending (holding SQLite's write lock) during the lookup.
        assert not memory_db.new and memory_db.query(Recipient).count() == 0
        raise ValueError("Could not geocode address: 'Nowhere'")

    monkeypatch.setattr(main, "geocode", geocode)
    body = {"channel": "email", "recipient": ME, "locations": ["Nowhere"]}
    assert api.post("/subscribe", json=body).status_code == 422
    assert memory_db.query(Recipient).count() == 0
