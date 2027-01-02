"""
The member page: sign-in by a mailed code, and a member's own subscriptions.

No network and no mail: SMTP is the stub from the email tests.
"""

import asyncio
import datetime as dt
import io
import json
import math
import re
from email.message import EmailMessage
from types import SimpleNamespace

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import object_session, sessionmaker

import opennight.main as main
from opennight import channels, lattice, messages, observations, photos
from opennight.channels import email as email_channel
from opennight.channels import inbox, inreach, push
from opennight.config import Settings, settings
from opennight.db import (
    AlertLog,
    Base,
    InReachConversation,
    Observation,
    PushDevice,
    ReachSite,
    Recipient,
    SignIn,
    Subscription,
    add_sign_in,
    recipient_for,
    utcnow,
)
from opennight.private import admin, json_api, member
from opennight.public import common
from opennight.public.common import Budget

from .garmin_fake import BASE as GARMIN
from .garmin_fake import CONV, TOKEN1, FakeGarmin
from .test_dashboard import _run_node
from .test_email import FakeSMTP

BASE = "https://aurora.example.net"
ME = "me@example.com"
OTHER = "other@example.com"
NEW = "new@example.com"
PHONE = "+15551234567"
# UTC.  Midnight, and dark, at every place in `people`; noon is 12 hours away.
NIGHT = dt.datetime(2026, 1, 15, 7, 0)
HOUR = dt.timedelta(hours=1)

# Every member route, read from the app so that a new one is covered too.
ROUTES = sorted(
    (method, re.sub(r"\{\w+\}", "1", r.path))
    for r in main.app.routes
    if r.path.startswith(("/account", "/api/member/"))
    for method in r.methods - {"HEAD"}
)
OPEN = (
    "/account",
    "/account/observations",
    "/api/member/code",
    "/api/member/signin",
    "/api/member/email/confirm",
    "/api/member/email/undo",
    "/api/member/unsubscribe/1",
    "/api/member/push/shown",
    "/api/member/push/answer",
)
GUARDED = [(m, p) for m, p in ROUTES if p not in OPEN]


@pytest.fixture
def on(monkeypatch):
    """The member page switched on, with the mail limits forgotten."""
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


def signed(who: Recipient) -> str:
    """The token of one more browser *who* is signed in on."""
    db = object_session(who)
    assert db is not None
    token = add_sign_in(db, who.id)
    db.commit()
    return token


def bearer(who: Recipient) -> dict[str, str]:
    return {"Authorization": f"Bearer {signed(who)}"}


def sent() -> list:
    return [msg for conn in FakeSMTP.instances for msg in conn.sent]


# ── Off unless PUBLIC_BASE_URL is set ─────────────────────────────────────────


def test_the_route_list_is_what_this_file_expects():
    assert ROUTES == [
        ("DELETE", "/api/member/observations/1"),
        ("DELETE", "/api/member/observations/1/photo"),
        ("DELETE", "/api/member/observations/1/photo/public"),
        ("DELETE", "/api/member/push/1"),
        ("DELETE", "/api/member/subscriptions/1"),
        ("DELETE", "/api/member/token"),
        ("GET", "/account"),
        ("GET", "/account/observations"),
        ("GET", "/api/member/me"),
        ("GET", "/api/member/observations"),
        ("GET", "/api/member/observations/1/photo"),
        ("GET", "/api/member/push"),
        ("GET", "/api/member/unsubscribe/1"),
        ("PATCH", "/api/member/subscriptions/1"),
        ("POST", "/api/member/code"),
        ("POST", "/api/member/email"),
        ("POST", "/api/member/email/confirm"),
        ("POST", "/api/member/email/undo"),
        ("POST", "/api/member/observations"),
        ("POST", "/api/member/pause"),
        ("POST", "/api/member/push"),
        ("POST", "/api/member/push/answer"),
        ("POST", "/api/member/push/shown"),
        ("POST", "/api/member/push/test"),
        ("POST", "/api/member/push/this"),
        ("POST", "/api/member/signin"),
        ("POST", "/api/member/subscriptions"),
        ("POST", "/api/member/token"),
        ("POST", "/api/member/unsubscribe/1"),
        ("PUT", "/api/member/observations/1"),
        ("PUT", "/api/member/observations/1/photo"),
        ("PUT", "/api/member/observations/1/photo/public"),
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
    token = signed(people[ME][0])
    assert api.get(f"/api/member/me?token={token}").status_code == 401
    assert api.get(f"/account/{token}").status_code == 404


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
                "lat": sub.lat,
                "lon": sub.lon,
                "threshold": 30.0,
                "max_drive_minutes": None,
                "sighting_km": None,
                "active": True,
                "notify": True,
                "email": True,
                "nickname": None,
                "score": None,
            }
        ],
        "alerted_sites": [],
        "photos": False,
        "push_key": None,
        "has_device": False,
        "is_admin": False,
    }
    assert (
        OTHER not in r.text
        and "Bozeman" not in r.text
        and who.manage_token not in r.text
    )


def test_a_place_shows_the_score_of_its_last_check(api, on, people, memory_db):
    """Only a check at home of the last hour: not a reach site's, nor an old one's."""
    who, sub = people[ME]
    now = utcnow()

    def score():
        r = api.get("/api/member/me", headers=bearer(who))
        return r.json()["subscriptions"][0]["score"]

    def log(minutes, value, **kw):
        at = now - dt.timedelta(minutes=minutes)
        kw = {"subscription_id": sub.id} | kw
        memory_db.add(AlertLog(checked_at=at, visibility_score=value, **kw))
        memory_db.commit()

    log(61, 70.0)
    log(1, 90.0, site_id=1)
    log(1, 80.0, subscription_id=people[OTHER][1].id)
    assert score() is None
    log(20, 10.0)
    log(5, 12.5)
    assert score() == 12.5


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


@pytest.mark.parametrize("method,path", [(m, p) for m, p in GUARDED if "/1" in p])
def test_an_id_too_large_for_the_database_is_refused(api, on, people, method, path):
    """SQLite's integer ends at 2**63 - 1: a larger id is a 422, not a failed query."""
    r = api.request(
        method,
        path.replace("/1", f"/{2**63}"),
        headers=bearer(people[ME][0]),
        json={},
    )
    assert r.status_code == 422
    assert "path" in [e["loc"][0] for e in r.json()["detail"]]


def test_pause_turns_off_only_my_subscriptions(api, on, people, memory_db):
    r = api.post("/api/member/pause", headers=bearer(people[ME][0]))
    assert r.status_code == 200
    assert [s["active"] for s in r.json()["subscriptions"]] == [False]
    for address, (_, sub) in people.items():
        memory_db.refresh(sub)
        assert sub.active is (address != ME)


# ── The link in an alert email ────────────────────────────────────────────────


def stop(api, token, **body):
    return api.post(f"/api/member/unsubscribe/{token}", **body)


def test_the_link_in_an_alert_turns_off_that_member_only(api, on, people, memory_db):
    who, sub = people[ME]
    who.unsubscribe_token = "stop-me"
    memory_db.commit()

    def off():
        memory_db.expire_all()
        return [address for address, (_, s) in people.items() if not s.active]

    # Opening it shows the page with the button.
    r = api.get("/api/member/unsubscribe/stop-me", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/account#stop=stop-me"
    unknown = stop(api, "nobody")
    assert off() == []

    # What a mail program's own button sends (RFC 8058).
    r = stop(api, "stop-me", data={"List-Unsubscribe": "One-Click"})
    assert off() == [ME]
    # A stranger's guess is answered like the real one.
    assert (r.status_code, r.content) == (unknown.status_code, unknown.content)
    assert dict(r.headers) == dict(unknown.headers)
    assert r.status_code == 204 and r.headers["cache-control"] == "no-store"

    # Without a body too, again after the alerts were turned on; it signs nobody in.
    sub.active = True
    memory_db.commit()
    assert stop(api, "stop-me").status_code == 204 and off() == [ME]
    headers = {"Authorization": "Bearer stop-me"}
    assert api.get("/api/member/me", headers=headers).status_code == 401


def test_a_made_up_stop_link_writes_nothing_and_a_real_one_is_logged(
    api, on, people, memory_db, caplog
):
    """No limit a flood could spend for everyone: a token nobody has only reads."""
    who, sub = people[ME]
    who.unsubscribe_token = "real"
    memory_db.commit()
    writes = []
    event.listen(memory_db.get_bind(), "before_cursor_execute", _note_writes(writes))
    for _ in range(100):
        assert stop(api, "made-up").status_code == 204
    assert writes == [] and "stopped their alerts" not in caplog.text
    with caplog.at_level("INFO"):
        assert stop(api, "real").status_code == 204
    # Said once, by the recipient's id and not by the token.
    said = [r.getMessage() for r in caplog.records if r.name == member.log.name]
    assert writes and said == [
        f"Recipient {who.id} stopped their alerts with the link in an email."
    ]


def _note_writes(writes):
    def note(conn, cursor, statement, *rest):
        if statement.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")):
            writes.append(statement)

    return note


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
        "lat": sub.lat,
        "lon": sub.lon,
        "threshold": 55.5,
        "max_drive_minutes": 90,
        "sighting_km": None,
        "active": False,
        "notify": True,
        "email": True,
        "nickname": None,
        "score": None,
    }

    # 0 and null both turn reach off, as on POST /subscribe.
    for off in (0, None):
        sub.max_drive_minutes = 90
        memory_db.commit()
        r = api.patch(url, headers=bearer(who), json={"max_drive_minutes": off})
        assert r.json()["max_drive_minutes"] is None
        memory_db.refresh(sub)
        assert sub.max_drive_minutes is None and sub.threshold == 55.5

    # A sighting's place is known to about 50 km, so no distance is shorter.
    for sent, kept in ((250, 250), (10, 50), (0, None)):
        r = api.patch(url, headers=bearer(who), json={"sighting_km": sent})
        assert r.json()["sighting_km"] == kept

    # Nothing but these fields can be set.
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
        {"max_drive_minutes": lattice.MAX_DRIVE_MINUTES + 1},
        {"max_drive_minutes": -5},
        {"sighting_km": 501},
        {"sighting_km": -1},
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


def test_only_the_host_can_set_a_threshold_below_one(
    api, on, people, memory_db, monkeypatch
):
    who, sub = people[ME]
    url = f"/api/member/subscriptions/{sub.id}"
    for low in (0, 0.99):
        # At 0 a place alerts as often as the cooldown allows.
        r = api.patch(
            url, headers=bearer(who), json={"threshold": low, "active": False}
        )
        assert r.status_code == 422
        assert r.json() == {"detail": 'The lowest "Alert at" is 1.'}
    memory_db.refresh(sub)
    # Nothing of a refused change is kept.
    assert (sub.threshold, sub.active) == (30, True)
    r = api.patch(url, headers=bearer(who), json={"threshold": 1})
    assert r.status_code == 200 and r.json()["threshold"] == 1

    # A place that is lower already keeps its value while something else changes.
    sub.threshold = 0.5
    memory_db.commit()
    r = api.patch(url, headers=bearer(who), json={"max_drive_minutes": 60})
    assert r.status_code == 200 and r.json()["threshold"] == 0.5

    # The host's own sign-in may go to 0, for a drill.
    monkeypatch.setattr(settings, "admin_email", ME)
    r = api.patch(url, headers=bearer(who), json={"threshold": 0})
    assert r.status_code == 200 and r.json()["threshold"] == 0
    other, theirs = people[OTHER]
    r = api.patch(
        f"/api/member/subscriptions/{theirs.id}",
        headers=bearer(other),
        json={"threshold": 0},
    )
    assert r.status_code == 422


# ── My observations ───────────────────────────────────────────────────────────


@pytest.fixture
def night(monkeypatch):
    """The server's clock stopped an hour after NIGHT."""
    monkeypatch.setattr(member, "utcnow", lambda: NIGHT + HOUR)


def sky(db, sub, when) -> AlertLog:
    """What the check cycle logged about a place at *when*."""
    row = AlertLog(subscription_id=sub.id, checked_at=when)
    db.add(row)
    db.commit()
    return row


def report(api, who, sub_id, when=NIGHT, **body):
    """Report a night at one of my places (*sub_id*), or with ``location=`` elsewhere."""
    body = {"observed_at": f"{when.isoformat()}Z", "saw_aurora": True} | body
    return api.post(
        "/api/member/observations",
        headers=bearer(who),
        json={"subscription_id": sub_id} | body,
    )


def my_reports(api, who):
    """All of my reports, newest first, as the page of them gets them."""
    return api.get("/api/member/observations", headers=bearer(who)).json()


def test_a_report_labels_the_nearest_snapshot_of_that_place(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    second = Subscription(
        channel="email",
        recipient=ME,
        recipient_id=who.id,
        address="Bear Lake",
        lat=41.9,
        lon=-111.3,
        threshold=30,
    )
    memory_db.add(second)
    memory_db.commit()
    sky(memory_db, place, NIGHT - 2 * HOUR)
    near = sky(memory_db, place, NIGHT + dt.timedelta(minutes=20))
    # Nearer in time, but not the place the report is about.
    sky(memory_db, second, NIGHT)
    sky(memory_db, people[OTHER][1], NIGHT)

    r = report(
        api,
        who,
        place.id,
        # Any offset is the same instant.
        observed_at="2026-01-15T00:00:00-07:00",
        saw_aurora=False,
        intensity=0,
        note="  thin cloud ",
        clouds="partly",
    )

    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    # No body: the header names the report, and the list of them has it.
    assert r.content == b"" and r.headers["location"].startswith("/api/member/obs")
    assert my_reports(api, who) == [
        {
            "observed_at": "2026-01-15T07:00:00Z",
            "timezone": "America/Denver",
            "place": "Logan, UT",
            "nickname": None,
            "saw_aurora": False,
            "intensity": 0,
            "clouds": "partly",
            "note": "thin cloud",
            "linked": True,
            "elsewhere": False,
            "id": memory_db.query(Observation).one().id,
            "photo": None,
            "public": False,
            "lat": 41.7,
            "lon": -111.8,
            # Nothing but the time was logged in this test.
            "sky": {
                "score": None,
                "cloud_cover": None,
                "kp_index": None,
                "moon_illumination": None,
                "reconstructed": False,
            },
        }
    ]
    obs = memory_db.query(Observation).one()
    assert (obs.recipient, obs.subscription_id, obs.alert_log_id) == (
        ME,
        place.id,
        near.id,
    )
    assert (obs.source, obs.observed_at) == ("member_page", NIGHT)
    assert (obs.saw_aurora, obs.intensity, obs.note) == (False, 0, "thin cloud")
    assert obs.clouds == "partly"


def test_a_place_that_is_someone_elses_is_refused_like_a_missing_one(
    api, on, night, people, memory_db
):
    who = people[ME][0]
    theirs = people[OTHER][1]
    sky(memory_db, theirs, NIGHT)
    r = report(api, who, theirs.id)
    assert r.status_code == 404
    assert r.json() == report(api, who, 9999).json()
    assert memory_db.query(Observation).count() == 0


@pytest.mark.parametrize(
    "when,logged,status",
    [
        (NIGHT, NIGHT, 201),
        # Any night since the weather archive starts.
        (NIGHT - dt.timedelta(days=30), None, 201),
        (dt.datetime(1939, 12, 31, 7), None, 422),
        # A phone's clock may run up to 5 minutes ahead of the server's.
        (NIGHT + HOUR + dt.timedelta(minutes=5), None, 201),
        (NIGHT + HOUR + dt.timedelta(minutes=6), None, 422),
        # Noon: the fit would learn that a clear day hides the aurora.
        (NIGHT - 12 * HOUR, None, 422),
        # Twilight, the sun about 5 degrees down: alerts go out then too.
        (NIGHT - 6.25 * HOUR, None, 201),
    ],
)
def test_a_report_the_fit_could_not_use_is_refused_and_not_stored(
    api, on, night, people, memory_db, when, logged, status
):
    who, place = people[ME]
    sky(memory_db, place, logged or when)
    r = report(api, who, place.id, when)
    assert r.status_code == status
    assert memory_db.query(Observation).count() == (status == 201)
    if status != 201:
        # A sentence the page can show, not a list of field errors.
        assert isinstance(r.json()["detail"], str)


@pytest.mark.parametrize(
    "body",
    [
        {"observed_at": "2026-01-15"},  # no time
        # The ends of the calendar, which have no UTC time.
        {"observed_at": "9999-12-31T23:59:59-23:59"},
        {"observed_at": "0001-01-01T00:00:00+23:59"},
        {"saw_aurora": None},
        {"intensity": 4},
        {"intensity": -1},
        {"clouds": "overcast"},
        {"note": "x" * 501},
        {"subscription_id": 2**63},
        # One place: a subscription or a typed one, not both and not neither.
        {"location": "Snowville"},
        {"subscription_id": None},
    ],
)
def test_a_report_with_values_that_make_no_sense_is_refused(
    api, on, night, people, memory_db, body
):
    who, place = people[ME]
    sky(memory_db, place, NIGHT)
    assert report(api, who, place.id, **body).status_code == 422
    assert memory_db.query(Observation).count() == 0


def test_a_second_report_for_the_same_snapshot_replaces_the_first(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    snapshot = sky(memory_db, place, NIGHT)
    later = sky(memory_db, place, NIGHT + HOUR)

    report(api, who, place.id, intensity=2, note="arc in the north", clouds="clear")
    r = report(api, who, place.id, NIGHT + dt.timedelta(minutes=10), saw_aurora=False)
    assert r.status_code == 201 and len(my_reports(api, who)) == 1
    obs = memory_db.query(Observation).one()
    assert obs.alert_log_id == snapshot.id
    assert (obs.saw_aurora, obs.intensity, obs.note) == (False, None, None)
    assert obs.clouds is None
    assert obs.observed_at == NIGHT + dt.timedelta(minutes=10)

    # Another snapshot of the same night is another label.
    report(api, who, place.id, NIGHT + HOUR)
    assert [o["saw_aurora"] for o in my_reports(api, who)] == [True, False]
    assert {o.alert_log_id for o in memory_db.query(Observation)} == {
        snapshot.id,
        later.id,
    }


def test_a_second_report_does_not_take_over_a_photo(
    api, on, night, places, people, memory_db
):
    who, place = people[ME]
    sky(memory_db, place, NIGHT)
    alert = drive_alert(memory_db, place, NIGHT - 2 * HOUR)
    assert report(api, who, place.id, intensity=3).status_code == 201
    assert elsewhere(api, who, intensity=3).status_code == 201
    assert report(api, who, None, alert_id=alert.id, intensity=3).status_code == 201
    for obs in memory_db.query(Observation):
        obs.photo, obs.photo_public_at = f"name{obs.id}", NIGHT
    memory_db.commit()

    # The same logged sky, the same hour at the typed place, the same alert.
    again = {"when": NIGHT + dt.timedelta(minutes=10), "saw_aurora": False}
    for r in (
        report(api, who, place.id, **again),
        elsewhere(api, who, **again),
        report(api, who, None, alert_id=alert.id, **again),
    ):
        assert r.status_code == 409 and '"Edit"' in r.json()["detail"]
    memory_db.expire_all()
    for obs in memory_db.query(Observation):
        assert (obs.saw_aurora, obs.intensity, obs.observed_at) == (True, 3, NIGHT)
        assert obs.photo == f"name{obs.id}" and obs.photo_public_at == NIGHT
    assert memory_db.query(Observation).count() == 3


def drive_alert(db, sub, when, name="Snowville, UT") -> AlertLog:
    """A "worth the drive" alert sent for *sub* at *when*: the site's snapshot."""
    site = ReachSite(grid_key=f"25:{when}:{sub.id}", lat=41.93, lon=-112.71, name=name)
    row = AlertLog(subscription_id=sub.id, checked_at=when, alerted=True, site=site)
    db.add(row)
    db.commit()
    return row


def test_a_report_at_the_site_an_alert_sent_me_to_labels_that_alert(
    api, on, night, people, memory_db, monkeypatch
):
    who, home = people[ME]
    alert = drive_alert(memory_db, home, NIGHT - 2 * HOUR)
    last_night = drive_alert(memory_db, home, NIGHT - 24 * HOUR, name=None)
    # Not offered: too old, someone else's, and what was logged about home.
    old = drive_alert(memory_db, home, NIGHT - 8 * 24 * HOUR)
    theirs = drive_alert(memory_db, people[OTHER][1], NIGHT - HOUR)
    sky(memory_db, home, NIGHT)

    me = api.get("/api/member/me", headers=bearer(who)).json()
    # A site that has no name yet goes by its coordinates.
    assert me["alerted_sites"] == [
        {
            "id": alert.id,
            "place": "Snowville, UT",
            "sent_at": "2026-01-15T05:00:00Z",
            "timezone": "America/Denver",
        },
        {
            "id": last_night.id,
            "place": "41.93, -112.71",
            "sent_at": "2026-01-14T07:00:00Z",
            "timezone": "America/Denver",
        },
    ]

    r = report(api, who, None, alert_id=alert.id, intensity=3)
    assert r.status_code == 201
    # Listed under the site's name, at the site and not at home.
    assert [
        (o["place"], o["linked"], o["lat"], o["lon"]) for o in my_reports(api, who)
    ] == [("Snowville, UT", True, 41.93, -112.71)]
    obs = memory_db.query(Observation).one()
    assert (obs.alert_log_id, obs.subscription_id) == (alert.id, home.id)
    assert (obs.lat, obs.lon, obs.observed_at) == (41.93, -112.71, NIGHT)
    # One label per alert: a second report replaces it, as a reply would.
    report(api, who, None, alert_id=alert.id, saw_aurora=False)
    assert [o["saw_aurora"] for o in my_reports(api, who)] == [False]

    noon = f"{(NIGHT - 12 * HOUR).isoformat()}Z"
    for body, status, why in (
        ({"alert_id": old.id}, 404, "No such alert"),
        ({"alert_id": theirs.id}, 404, "No such alert"),
        ({"alert_id": alert.id, "subscription_id": home.id}, 422, ""),
        # The night after, and before it was sent: not this alert's sky.
        ({"alert_id": last_night.id}, 422, "12 hours after"),
        ({"alert_id": alert.id, "observed_at": "2026-01-15T04:00:00Z"}, 422, "12 h"),
        # In time for last night's alert, but the sun was up at the site.
        ({"alert_id": last_night.id, "observed_at": noon}, 422, "sun was up"),
        ({"alert_id": alert.id, "observed_at": "2026-01-14T20:00"}, 422, "12 h"),
        ({"alert_id": alert.id, "observed_at": "0001-01-01T00:00"}, 422, "12 h"),
    ):
        r = report(api, who, None, **body)
        assert r.status_code == status and why in r.text, body
    assert memory_db.query(Observation).count() == 1

    monkeypatch.setattr(member, "_LAST_SITES", 1)
    me = api.get("/api/member/me", headers=bearer(who)).json()
    assert [a["id"] for a in me["alerted_sites"]] == [alert.id]


SNOWVILLE = (41.93, -112.71)


@pytest.fixture
def places(monkeypatch):
    """The place search knows one name; coordinates never reach the network."""

    def geocode(text):
        if text == "Snowville":
            return SNOWVILLE
        assert text[0].isdigit(), text
        return json_api.geocode(text)

    monkeypatch.setattr(common, "geocode", geocode)


def elsewhere(api, who, where="Snowville", when=NIGHT, **body):
    return report(api, who, None, when, location=where, **body)


def test_the_repeated_hour_after_an_alert_is_the_one_after_it(
    api, on, people, memory_db, monkeypatch
):
    """Sent at the second 1:15 AM of the night the clocks go back."""
    sent = dt.datetime(2025, 11, 2, 8, 15)
    monkeypatch.setattr(member, "utcnow", lambda: sent + HOUR)
    who, home = people[ME]
    alert = drive_alert(memory_db, home, sent)
    r = report(api, who, None, alert_id=alert.id, observed_at="2025-11-02T01:45")
    assert r.status_code == 201
    assert memory_db.query(Observation).one().observed_at == dt.datetime(
        2025, 11, 2, 8, 45
    )


def test_a_report_somewhere_else_waits_for_its_conditions(
    api, on, night, places, people, memory_db
):
    who, home = people[ME]
    # Logged for home at that very minute, but the report is not about home.
    sky(memory_db, home, NIGHT)

    r = elsewhere(api, who, intensity=3, note="pillars")
    assert r.status_code == 201
    assert my_reports(api, who) == [
        {
            "observed_at": "2026-01-15T07:00:00Z",
            "timezone": "America/Denver",
            "place": "Snowville",
            "nickname": None,
            "saw_aurora": True,
            "intensity": 3,
            "clouds": None,
            "note": "pillars",
            "linked": False,
            "elsewhere": True,
            "id": memory_db.query(Observation).one().id,
            "photo": None,
            "public": False,
            "lat": 41.93,
            "lon": -112.71,
            "sky": None,
        }
    ]
    obs = memory_db.query(Observation).one()
    assert (obs.recipient, obs.subscription_id, obs.alert_log_id) == (ME, None, None)
    assert (obs.lat, obs.lon, obs.place) == (*SNOWVILLE, "Snowville")
    assert (obs.source, obs.observed_at) == ("member_page", NIGHT)

    # The same place in the same clock hour is the same sky: the newer answer.
    elsewhere(api, who, when=NIGHT + dt.timedelta(minutes=59), saw_aurora=False)
    assert [o["saw_aurora"] for o in my_reports(api, who)] == [False]
    # The next hour is its own label, however close, and so is another member's.
    assert elsewhere(api, who, when=NIGHT + HOUR).status_code == 201
    assert len(my_reports(api, who)) == 2
    assert elsewhere(api, people[OTHER][0]).status_code == 201
    assert len(my_reports(api, people[OTHER][0])) == 1
    memory_db.query(Observation).filter(
        Observation.observed_at == NIGHT + HOUR
    ).delete()
    memory_db.query(Observation).filter(Observation.recipient == OTHER).delete()
    memory_db.commit()
    # Coordinates need no search.  Later that night, and another place, are new.
    elsewhere(api, who, "41.93,-112.71", NIGHT - 2 * HOUR)
    assert [o["place"] for o in my_reports(api, who)] == ["Snowville", "41.93,-112.71"]
    assert elsewhere(api, who, "41.5,-112.0").status_code == 201
    assert len(my_reports(api, who)) == 3
    # A report at home that night is its own label, on home's snapshot.
    assert report(api, who, home.id).status_code == 201
    assert [o["linked"] for o in my_reports(api, who)].count(True) == 1
    assert memory_db.query(Observation).count() == 4


@pytest.mark.parametrize(
    "where,typed,utc,zone",
    [
        ("46.78,-92.1", "2025-11-12T22:00", (2025, 11, 13, 4), "America/Chicago"),
        ("46.78,-92.1", "2024-10-10T22:00", (2024, 10, 11, 3), "America/Chicago"),
        ("50.11,-89.39", "2022-07-17T01:06", (2022, 7, 17, 5, 6), "America/Toronto"),
        ("33.45,-112.07", "2024-05-10T22:00", (2024, 5, 11, 5), "America/Phoenix"),
        # The hour that comes twice, and the one that is skipped.
        (
            "41.93,-112.71",
            "2025-11-02T01:30:00",
            (2025, 11, 2, 7, 30),
            "America/Denver",
        ),
        ("41.93,-112.71", "2025-03-09 02:30", (2025, 3, 9, 9, 30), "America/Denver"),
    ],
)
def test_a_time_without_an_offset_is_local_time_at_the_place(
    api, on, night, people, memory_db, where, typed, utc, zone
):
    """Not the time zone of whoever reports it, or of the server."""
    r = elsewhere(api, people[ME][0], where, observed_at=typed)
    assert r.status_code == 201
    assert memory_db.query(Observation).one().observed_at == dt.datetime(*utc)
    assert my_reports(api, people[ME][0])[0]["timezone"] == zone


def test_a_time_without_an_offset_at_one_of_my_places(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    sky(memory_db, place, NIGHT)
    assert report(api, who, place.id, observed_at="2026-01-15T00:00").status_code == 201
    assert memory_db.query(Observation).one().observed_at == NIGHT


@pytest.mark.parametrize(
    "where,when,status",
    [
        ("Nowhere at all", NIGHT, 422),
        ("95,200", NIGHT, 422),  # not on the globe
        ("x", NIGHT, 422),  # too short to be a place
        ("Snowville", NIGHT - 12 * HOUR, 422),  # noon there
        ("Snowville", NIGHT + HOUR + dt.timedelta(minutes=6), 422),
        ("Snowville", dt.datetime(1939, 12, 31, 7), 422),  # before the archive
        # The ends of the calendar, which have no UTC time.
        ("Snowville", "0001-01-01T00:00:00+23:59", 422),
        ("Snowville", "9999-12-31T23:59:59-23:59", 422),
        ("Snowville", "0001-01-01T00:00", 422),
        ("Snowville", "9999-12-31T23:59", 422),
        ("The search is down", NIGHT, 502),
    ],
)
def test_a_report_somewhere_else_that_cannot_be_used_is_not_stored(
    api, on, night, people, memory_db, monkeypatch, where, when, status
):
    def geocode(text):
        if text == "Snowville":
            return SNOWVILLE
        if text == "Nowhere at all":
            raise ValueError("Could not geocode address")
        if text == "The search is down":
            raise TimeoutError("Nominatim did not answer")
        return json_api.geocode(text)  # "lat,lon": no network

    monkeypatch.setattr(common, "geocode", geocode)
    if isinstance(when, str):
        r = elsewhere(api, people[ME][0], where, observed_at=when)
    else:
        r = elsewhere(api, people[ME][0], where, when)
    assert r.status_code == status
    assert memory_db.query(Observation).count() == 0


def test_a_report_takes_a_plus_code_and_says_what_to_paste_for_an_unknown_street(
    api, on, night, people, memory_db, monkeypatch
):
    who = people[ME][0]

    def geocode(text):
        if text == "12 N Frk Rd, Snowville, UT":
            raise ValueError("Could not geocode address")
        return json_api.geocode(text)  # a full plus code: no network

    monkeypatch.setattr(common, "geocode", geocode)
    # What Google Maps shows for a spot: the report is at the middle of that cell.
    r = elsewhere(api, who, "85H9W7CR+22")
    assert r.status_code == 201
    obs = memory_db.query(Observation).one()
    assert (obs.lat, obs.lon) == pytest.approx((41.9200625, -112.7099375), abs=1e-9)
    assert obs.place == "85H9W7CR+22"
    # A street the map lacks is refused, not put in its town.
    r = elsewhere(api, who, "12 N Frk Rd, Snowville, UT")
    assert r.status_code == 422
    assert "plus code from Google Maps" in r.json()["detail"]
    assert "N Frk" not in r.text
    # A short code pasted without its town is told so.
    r = elsewhere(api, who, "W7CR+22")
    assert r.status_code == 422 and "needs its town" in r.json()["detail"]
    assert memory_db.query(Observation).count() == 1
    # A full code is not a search: it works with the allowance spent.
    spent = Budget(per_minute=1, per_day=1)
    spent.take()
    monkeypatch.setattr(member, "_place_budget", spent)
    assert elsewhere(api, who, "85H9W7CR+23", NIGHT - HOUR).status_code == 201
    assert elsewhere(api, who, "W7CR+23 Snowville", NIGHT - HOUR).status_code == 429


@pytest.mark.parametrize(
    "when",
    [NIGHT - 8 * 24 * HOUR, dt.datetime(2024, 10, 11, 4), dt.datetime(1940, 1, 1, 7)],
)
def test_an_old_night_is_taken_at_a_typed_place_and_at_mine(
    api, on, night, places, people, memory_db, when
):
    who, home = people[ME]
    r = elsewhere(api, who, when=when)
    assert r.status_code == 201
    assert [(o["place"], o["linked"]) for o in my_reports(api, who)] == [
        ("Snowville", False)
    ]
    assert report(api, who, home.id, when).status_code == 201
    assert ("Logan, UT", False) in [
        (o["place"], o["linked"]) for o in my_reports(api, who)
    ]


@pytest.mark.parametrize("logged,linked", [(59, False), (60, True)])
def test_a_report_from_a_place_with_its_alerts_off_waits_for_its_conditions(
    api, on, night, people, memory_db, logged, linked
):
    """Nothing is logged there, so its sky is looked up as for a typed place."""
    who, place = people[ME]
    place.active = False
    memory_db.commit()
    # Within 3 hours of the report is near enough, one minute more is not.
    when = NIGHT - 4 * HOUR
    row = sky(memory_db, place, NIGHT - dt.timedelta(minutes=logged))
    assert report(api, who, place.id, when).status_code == 201
    obs = memory_db.query(Observation).one()
    assert obs.alert_log_id == (row.id if linked else None)
    if not linked:
        # What backfill.link_pending looks for.
        assert (obs.subscription_id, obs.lat, obs.lon) == (None, place.lat, place.lon)
        assert obs.place == place.address


def test_an_old_night_at_my_place_is_not_put_on_an_old_row_of_the_log(
    api, on, night, people, memory_db
):
    """The log's old rows hold other inputs: the fit would learn from wrong ones."""
    who, place = people[ME]
    for days, linked in ((6, True), (30, False)):
        when = NIGHT - dt.timedelta(days=days)
        row = sky(memory_db, place, when)
        assert report(api, who, place.id, when).status_code == 201
        obs = memory_db.query(Observation).order_by(Observation.id.desc()).first()
        assert obs.alert_log_id == (row.id if linked else None)


@pytest.mark.parametrize("first", ["waits", "is on the log"])
def test_a_second_report_at_my_place_replaces_the_first_wherever_that_went(
    api, on, night, people, memory_db, monkeypatch, first
):
    who, place = people[ME]
    if first == "waits":
        # Its alerts were off; the server logs the place only after the report.
        assert report(api, who, place.id).status_code == 201
        sky(memory_db, place, NIGHT + dt.timedelta(minutes=12))
    else:
        sky(memory_db, place, NIGHT)
        assert report(api, who, place.id).status_code == 201
        monkeypatch.setattr(member, "utcnow", lambda: NIGHT + dt.timedelta(days=9))
    assert report(api, who, place.id, saw_aurora=False).status_code == 201
    assert [o["saw_aurora"] for o in my_reports(api, who)] == [False]


def test_the_time_of_a_waiting_report_at_a_place_of_one_letter_can_be_corrected(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    place.address = "Å"
    memory_db.commit()
    assert report(api, who, place.id).status_code == 201
    (mine,) = my_reports(api, who)
    r = api.put(
        f"/api/member/observations/{mine['id']}",
        headers=bearer(who),
        json={"saw_aurora": True, "observed_at": "2026-01-14T22:30"},
    )
    assert r.status_code == 204
    assert memory_db.query(Observation).one().place == "Å"


def test_a_removed_place_is_neither_listed_nor_reported_from(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    path = f"/api/member/subscriptions/{place.id}"
    assert api.delete(path, headers=bearer(who)).status_code < 300
    assert api.get("/api/member/me", headers=bearer(who)).json()["subscriptions"] == []
    assert report(api, who, place.id).status_code == 404
    assert memory_db.query(Observation).count() == 0


def test_a_nickname_names_the_place_and_every_report_made_there(
    api, on, night, people, memory_db
):
    who, place = people[ME]
    path, token = f"/api/member/subscriptions/{place.id}", bearer(who)
    # One made by typing the coordinates, before the place had a name.
    assert elsewhere(api, who, "41.7,-111.8").status_code == 201
    assert elsewhere(api, who, "46.8,-92.1").status_code == 201
    r = api.patch(path, headers=token, json={"nickname": "  By the \n lake "})
    assert r.json()["nickname"] == "By the lake" and r.json()["address"] == "Logan, UT"
    assert {o["place"]: o["nickname"] for o in my_reports(api, who)} == {
        "41.7,-111.8": "By the lake",
        "46.8,-92.1": None,
    }
    # A neighbour in the same square does not take it over.
    memory_db.add(
        Subscription(
            channel="email",
            recipient=ME,
            recipient_id=who.id,
            address="Barn",
            nickname="Barn",
            lat=41.7002,
            lon=-111.8,
        )
    )
    memory_db.commit()
    assert elsewhere(api, who, "41.7002,-111.8").status_code == 201
    assert elsewhere(api, who, "41.7001,-111.8").status_code == 201
    names = {o["place"]: o["nickname"] for o in my_reports(api, who)}
    assert names["41.7,-111.8"] == names["41.7001,-111.8"] == "By the lake"
    assert names["41.7002,-111.8"] == "Barn"
    # Another change leaves it, and an empty one takes it away.
    api.patch(path, headers=token, json={"threshold": 40})
    memory_db.refresh(place)
    assert place.nickname == "By the lake"
    assert (
        api.patch(path, headers=token, json={"nickname": "x" * 41}).status_code == 422
    )
    assert (
        api.patch(path, headers=token, json={"nickname": " "}).json()["nickname"]
        is None
    )


def test_a_spot_is_named_as_a_place_with_its_alerts_off(
    api, on, night, people, memory_db
):
    who = people[ME][0]
    body = {
        "place": "46.8,-92.1",
        "spot": {"lat": 46.8, "lon": -92.1},
        "nickname": "Boat landing",
        "active": False,
    }
    add = lambda b: api.post(  # noqa: E731
        "/api/member/subscriptions", headers=bearer(who), json=b
    )
    r = add(body)
    assert r.status_code == 201
    spot = r.json()["subscriptions"][-1]
    assert (spot["nickname"], spot["active"]) == ("Boat landing", False)
    # Taken off and added again without a name, it has the one it had.
    path = f"/api/member/subscriptions/{spot['id']}"
    assert api.delete(path, headers=bearer(who)).status_code < 300
    again = add({"place": body["place"]}).json()["subscriptions"][-1]
    assert (again["id"], again["nickname"]) == (spot["id"], "Boat landing")
    assert again["active"] is True


def test_place_searches_come_out_of_one_allowance(
    api, on, night, places, people, memory_db, monkeypatch
):
    monkeypatch.setattr(member, "_place_budget", common.Budget(1, 1))
    who = people[ME][0]
    assert elsewhere(api, who).status_code == 201
    r = elsewhere(api, who, when=NIGHT - 2 * HOUR)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # Coordinates are not searched for, so they still work.
    assert elsewhere(api, who, "41.93,-112.71", NIGHT - 2 * HOUR).status_code == 201
    # A time that is refused anyway does not use it up.
    assert elsewhere(api, who, when=dt.datetime(1939, 12, 31, 7)).status_code == 422
    for typed in ("1939-12-30T22:00", "2027-01-15T22:00"):
        assert elsewhere(api, who, observed_at=typed).status_code == 422
    assert memory_db.query(Observation).count() == 2


def _moves_during_the_search(memory_db, monkeypatch, who):
    """The place search, with an email change of *who* confirmed while it runs."""

    def geocode(text):
        # Another request's write: this one's copy of the row is not told.
        memory_db.connection().exec_driver_sql(
            "UPDATE recipients SET manage_token = 'replaced-by-a-confirmed-change' "
            f"WHERE id = {who.id}"
        )
        return SNOWVILLE

    monkeypatch.setattr(common, "geocode", geocode)


def test_a_report_is_not_stored_under_an_address_that_moved_during_the_search(
    api, on, night, people, memory_db, monkeypatch
):
    """The search can take seconds, and an email change replaces the token."""
    who = people[ME][0]
    _moves_during_the_search(memory_db, monkeypatch, who)
    assert elsewhere(api, who).status_code == 401
    assert memory_db.query(Observation).count() == 0


def test_a_report_is_not_moved_for_an_address_that_moved_during_the_search(
    api, on, night, places, people, memory_db, monkeypatch
):
    who = people[ME][0]
    assert elsewhere(api, who, "46.78,-92.1").status_code == 201
    obs = memory_db.query(Observation).one()
    token = bearer(who)
    _moves_during_the_search(memory_db, monkeypatch, who)
    r = api.put(
        f"/api/member/observations/{obs.id}",
        headers=token,
        json={"saw_aurora": True, "intensity": 1, "location": "Snowville"},
    )
    assert r.status_code == 401
    memory_db.refresh(obs)
    assert (obs.lat, obs.lon, obs.place) == (46.78, -92.1, "46.78,-92.1")


def test_my_reports_are_listed_for_me_only_and_a_get_writes_nothing(
    api, on, people, memory_db, monkeypatch
):
    who, place = people[ME]
    theirs = people[OTHER][1]
    logged = sky(memory_db, place, NIGHT)
    logged.visibility_score, logged.cloud_cover = 42.0, 10.0
    logged.kp_index, logged.moon_illumination = 5.3, 0.3
    logged_theirs = sky(memory_db, theirs, NIGHT)
    logged_theirs.backfilled = True
    memory_db.add_all(
        [
            Observation(
                observed_at=NIGHT - i * HOUR,
                saw_aurora=i == 0,
                note=f"mine {i}",
                recipient=ME,
                subscription_id=place.id,
                alert_log_id=logged.id,
                source="email_reply" if i else "member_page",
            )
            for i in range(9)
        ]
        + [
            # Away from my places: waiting for its conditions, and named by
            # its coordinates when it came without a name (POST /report).
            Observation(
                observed_at=NIGHT - 9 * HOUR,
                saw_aurora=False,
                note="mine 9",
                recipient=ME,
                lat=41.93,
                lon=-112.71,
            ),
            Observation(
                observed_at=NIGHT - 10 * HOUR,
                saw_aurora=False,
                note="mine 10",
                recipient=ME,
                # POST /report with my address and a place: home's sky, not home.
                subscription_id=place.id,
                alert_log_id=logged.id,
                lat=41.93,
                lon=-112.71,
            ),
        ]
        + [
            Observation(
                observed_at=NIGHT,
                saw_aurora=True,
                note="theirs",
                recipient=OTHER,
                subscription_id=theirs.id,
                alert_log_id=logged_theirs.id,
            ),
            Observation(
                observed_at=NIGHT,
                saw_aurora=True,
                note="theirs, away",
                recipient=OTHER,
                lat=41.93,
                lon=-112.71,
            ),
            # A reply that found no alert has no place, and is of no use to the fit.
            Observation(observed_at=NIGHT, saw_aurora=True, note="lost", recipient=ME),
        ]
    )
    memory_db.commit()

    # The page of all reports gets every one of mine, the newest first.
    r = api.get("/api/member/observations", headers=bearer(who))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    everything = r.json()
    assert [o["note"] for o in everything] == [f"mine {i}" for i in range(11)]
    assert everything[0] == {
        "observed_at": "2026-01-15T07:00:00Z",
        "timezone": "America/Denver",
        "place": "Logan, UT",
        "nickname": None,
        "saw_aurora": True,
        "intensity": None,
        "clouds": None,
        "note": "mine 0",
        "linked": True,
        "elsewhere": False,
        "id": memory_db.query(Observation).filter_by(note="mine 0").one().id,
        "photo": None,
        "public": False,
        # Where I stood is the place's, and the sky is what was logged.
        "lat": 41.7,
        "lon": -111.8,
        "sky": {
            "score": 42.0,
            "cloud_cover": 10.0,
            "kp_index": 5.3,
            "moon_illumination": 0.3,
            "reconstructed": False,
        },
    }
    assert (everything[9]["place"], everything[9]["linked"]) == (
        "41.93, -112.71",
        False,
    )
    assert "theirs" not in r.text and "Bozeman" not in r.text
    assert (everything[9]["lat"], everything[9]["sky"]) == (41.93, None)
    # Named by where it was, not by the place whose sky it is linked to.
    assert everything[10]["place"] == "41.93, -112.71"
    assert (everything[10]["lat"], everything[10]["lon"]) == (41.93, -112.71)
    assert everything[10]["sky"]["score"] == 42.0
    assert "theirs" not in r.text and "Bozeman" not in r.text
    # No more than the limit, the newest first.
    monkeypatch.setattr(member, "_ALL_REPORTS", 3)
    r = api.get("/api/member/observations", headers=bearer(who))
    assert [o["note"] for o in r.json()] == ["mine 0", "mine 1", "mine 2"]
    # The other member sees their two and none of mine.
    r = api.get("/api/member/observations", headers=bearer(people[OTHER][0]))
    seen = {o["note"]: o for o in r.json()}
    assert sorted(seen) == ["theirs", "theirs, away"]
    assert seen["theirs"]["sky"]["reconstructed"] is True
    assert memory_db.query(Observation).count() == 14
    assert memory_db.query(AlertLog).count() == 2


# ── The token ─────────────────────────────────────────────────────────────────


def test_a_new_token_signs_the_old_one_out(api, on, people):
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


def me_status(api, token) -> int:
    headers = {"Authorization": f"Bearer {token}"}
    return api.get("/api/member/me", headers=headers).status_code


def test_signing_out_ends_that_browser_only(api, on, people, memory_db):
    phone, laptop = signed(people[ME][0]), signed(people[ME][0])
    other = signed(people[OTHER][0])
    r = api.delete("/api/member/token", headers={"Authorization": f"Bearer {phone}"})
    assert r.status_code == 204
    assert [me_status(api, t) for t in (phone, laptop, other)] == [401, 200, 200]


def test_signing_out_everywhere_else_leaves_other_members_signed_in(api, on, people):
    other = signed(people[OTHER][0])
    api.post("/api/member/token", headers=bearer(people[ME][0]))
    assert me_status(api, other) == 200


def test_the_database_holds_no_token_that_signs_in(api, on, people, memory_db):
    who = people[ME][0]
    token = signed(who)
    row = memory_db.query(SignIn).one()
    assert token not in (row.token_hash, who.manage_token)
    for stored_value in (row.token_hash, who.manage_token):
        assert me_status(api, stored_value) == 401


def test_a_browser_is_signed_out_after_90_days_without_a_visit(
    api, on, people, memory_db
):
    who = people[ME][0]
    token = signed(who)
    row = memory_db.query(SignIn).one()

    def unused_for(**ago):
        row.used_at = utcnow() - dt.timedelta(**ago)
        memory_db.commit()

    # A visit starts the 90 days again.  It is noted once a day, not each time.
    unused_for(days=89, hours=23)
    assert me_status(api, token) == 200
    assert utcnow() - row.used_at < dt.timedelta(minutes=1)
    unused_for(hours=23)
    before = row.used_at
    assert me_status(api, token) == 200 and row.used_at == before

    unused_for(days=90)
    assert me_status(api, token) == 401
    # The next sign-in, anyone's, clears it away.
    memory_db.expunge(row)
    signed(people[OTHER][0])
    assert [s.recipient_id for s in memory_db.query(SignIn)] == [people[OTHER][0].id]


# ── Signing in with a mailed code ─────────────────────────────────────────────


def ask(api, email):
    return api.post("/api/member/code", json={"email": email})


def sign_in(api, email, code):
    return api.post("/api/member/signin", json={"email": email, "code": code})


def code_in(msg) -> str:
    """The code as a sign-in mail shows it, like K7P-4XM."""
    (code,) = re.findall(r"^ +([A-Z2-9]{3}-[A-Z2-9]{3})$", msg.get_content(), re.M)
    return code


@pytest.fixture
def clock(monkeypatch):
    """Member's own clock, as a one-item list.  time.monotonic itself is also the event loop's."""
    now = [1000.0]
    monkeypatch.setattr(member, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def test_an_address_that_gets_no_alerts_is_told_so_a_few_times_a_day(
    api, on, smtp, people, memory_db
):
    """A member who types another address of theirs must not wait for a mail."""
    budget = member._no_alerts_budget
    assert (budget.per_minute, budget.per_day, budget.per_visitor) == (5, 50, 10)
    for n in range(5):
        told = ask(api, f"stranger{n}@example.com")
        assert (told.status_code, told.json()) == (404, {"detail": member.NO_ALERTS})
        assert told.headers["cache-control"] == "no-store"
    # With the cap spent a member is still mailed, and it took nothing from the cap.
    known = ask(api, f"  {ME.upper()} ")
    assert (known.status_code, known.json()) == (202, {"detail": member.CODE_ANSWER})
    assert [m["To"] for m in sent()] == [ME]
    assert len(budget._calls) == 5
    # Past the cap the answer is the member's, for a stranger and a closed account.
    people[OTHER][0].barred_at = utcnow()
    memory_db.commit()
    for address in ("stranger@example.com", OTHER):
        unknown = ask(api, address)
        assert (unknown.status_code, unknown.json()) == (
            known.status_code,
            known.json(),
        )
        assert unknown.headers["cache-control"] == known.headers["cache-control"]
        assert unknown.headers["content-length"] == known.headers["content-length"]
    assert [m["To"] for m in sent()] == [ME]


def test_a_code_never_holds_a_character_that_reads_as_another():
    assert not set(member._CODE_CHARS) & set("01OIL")
    assert len(set(member._CODE_CHARS)) == len(member._CODE_CHARS) == 31


def test_the_code_signs_in_once_however_it_is_typed(api, on, smtp, people, memory_db):
    who = people[ME][0]
    ask(api, ME)
    code = code_in(sent()[0])
    typed = f" {code.lower().replace('-', ' ')} "
    r = sign_in(api, f" {ME.upper()} ", typed)
    assert r.status_code == 200 and set(r.json()) == {"token"}
    mine = {"Authorization": f"Bearer {r.json()['token']}"}
    assert api.get("/api/member/me", headers=mine).json()["address"] == ME
    # Used up: it is gone from the row and opens nothing a second time.
    memory_db.refresh(who)
    assert (who.signin_code, who.signin_expires_at, who.signin_tries) == (None,) * 3
    again = sign_in(api, ME, code)
    assert (again.status_code, again.json()) == (403, {"detail": member._BAD_CODE})


def test_every_refusal_is_the_same(api, on, smtp, people, memory_db):
    ask(api, ME)
    code = code_in(sent()[0])
    recipient_for(memory_db, "sms", "odd@example.com")
    memory_db.commit()
    refused = [
        sign_in(api, ME, "AAA-AAA"),  # the wrong code
        sign_in(api, ME, ""),
        sign_in(api, ME, "é" * 6),
        sign_in(api, OTHER, code),  # a member who asked for none
        sign_in(api, "stranger@example.com", code),
        sign_in(api, "odd@example.com", code),  # not an email recipient
        sign_in(api, PHONE, code),  # not an address
    ]
    assert {(r.status_code, r.text) for r in refused} == {
        (403, '{"detail":"' + member._BAD_CODE + '"}')
    }
    # Three of the five tries went on ME's code; the code still works.
    assert sign_in(api, ME, code).status_code == 200


def test_an_empty_code_never_matches_a_code_that_is_gone(api, on, people, memory_db):
    """A code used a moment ago leaves no code: nothing typed must not equal that."""
    who = people[ME][0]
    who.signin_expires_at, who.signin_tries = utcnow() + HOUR, 0
    memory_db.commit()
    for typed in ("", "-", "0O1IL"):
        assert sign_in(api, ME, typed).status_code == 403


def test_five_wrong_tries_end_a_code(api, on, smtp, people, memory_db):
    who = people[ME][0]
    ask(api, ME)
    code = code_in(sent()[0])
    for _ in range(member._CODE_TRIES):
        assert sign_in(api, ME, "AAA-AAA").status_code == 403
    assert sign_in(api, ME, code).status_code == 403
    memory_db.refresh(who)
    # Refused tries after the fifth are not counted.
    assert who.signin_tries == member._CODE_TRIES


def test_a_code_stops_after_fifteen_minutes(api, on, smtp, people, memory_db):
    who = people[ME][0]
    ask(api, ME)
    code = code_in(sent()[0])
    memory_db.refresh(who)
    assert dt.timedelta(minutes=14) < who.signin_expires_at - utcnow()
    assert who.signin_expires_at - utcnow() <= dt.timedelta(minutes=15)
    who.signin_expires_at = utcnow() - dt.timedelta(seconds=1)
    memory_db.commit()
    assert sign_in(api, ME, code).status_code == 403


def test_a_new_code_replaces_the_one_before(api, on, smtp, people, clock):
    ask(api, ME)
    clock[0] += 61
    ask(api, ME)
    first, second = (code_in(m) for m in sent())
    assert first != second
    assert sign_in(api, ME, first).status_code == 403
    assert sign_in(api, ME, second).status_code == 200


def test_a_code_is_mailed_once_a_minute_and_twenty_times_a_day_per_address(
    api, on, smtp, people, monkeypatch, clock
):
    # More mails than the server sends in a minute; the cap has its own test.
    monkeypatch.setattr(member, "_link_budget", common.Budget(100, 100))
    assert ask(api, ME).status_code == 202
    clock[0] += 59
    assert ask(api, ME).json() == {"detail": member.CODE_ANSWER}
    assert len(sent()) == 1
    # Another member's minute is their own.
    ask(api, OTHER)
    assert [m["To"] for m in sent()] == [ME, OTHER]
    for _ in range(22):
        clock[0] += 61
        ask(api, ME)
    assert [m["To"] for m in sent()].count(ME) == 20
    clock[0] += 86_400
    ask(api, ME)
    assert [m["To"] for m in sent()].count(ME) == 21


def test_one_visitor_cannot_use_up_a_members_codes(
    api, on, smtp, people, monkeypatch, clock
):
    monkeypatch.setattr(member, "_link_budget", common.Budget(100, 100))
    other, mine = (TestClient(api.app, client=(ip, 1)) for ip in ("8.8.8.8", "1.1.1.1"))
    for _ in range(12):
        clock[0] += 61
        # The same answer past the limit: it must not tell who is a member.
        assert ask(other, ME).json() == {"detail": member.CODE_ANSWER}
    assert len(sent()) == 10
    clock[0] += 61
    ask(mine, ME)
    assert len(sent()) == 11


def test_one_visitor_cannot_use_up_the_servers_mails(
    api, on, smtp, people, monkeypatch
):
    assert member._link_budget.per_visitor == 30
    monkeypatch.setattr(member, "_link_budget", common.Budget(100, 100, 1))
    other, mine = (TestClient(api.app, client=(ip, 1)) for ip in ("8.8.8.8", "1.1.1.1"))
    assert ask(other, ME).json() == ask(other, OTHER).json()
    assert [m["To"] for m in sent()] == [ME]
    member._code_sent.clear()
    ask(mine, OTHER)
    assert [m["To"] for m in sent()] == [ME, OTHER]


def test_one_visitor_is_told_of_unknown_addresses_a_few_times_a_day(
    api, on, smtp, people, monkeypatch
):
    monkeypatch.setattr(member._no_alerts_budget, "per_minute", 99)
    other, mine = (TestClient(api.app, client=(ip, 1)) for ip in ("8.8.8.8", "1.1.1.1"))
    told = [ask(other, f"s{n}@example.com").status_code for n in range(11)]
    assert told == [404] * 10 + [202]
    assert ask(mine, "s@example.com").status_code == 404


@pytest.mark.parametrize(
    "route, budget", [("shown", "_shown_budget"), ("answer", "_answer_budget")]
)
def test_one_visitor_cannot_use_up_everyones_notification_answers(
    api, on, monkeypatch, route, budget
):
    day = getattr(member, budget)
    assert day.per_visitor and day.per_visitor <= day.per_day / 5
    monkeypatch.setattr(member, budget, Budget(99, 99, 1))
    other, mine = (TestClient(api.app, client=(ip, 1)) for ip in ("8.8.8.8", "1.1.1.1"))
    guess = {"key": "x", "saw_aurora": True} if route == "answer" else {"key": "x"}
    sent_by = [
        who.post(f"/api/member/push/{route}", json=guess).status_code
        for who in (other, other, mine)
    ]
    assert sent_by == [204, 429, 204]


def test_visitors_behind_an_untrusted_proxy_are_not_counted_together(api, on, people):
    gateway = TestClient(api.app, client=("172.17.0.1", 1))
    for _ in range(member._TRIES_PER_VISITOR + 1):
        assert sign_in(gateway, ME, "AAA-AAA").status_code == 403


def test_one_visitor_can_try_a_few_codes_a_day(api, on, smtp, people, monkeypatch):
    monkeypatch.setattr(member, "_MAX_TRIERS", 2)
    ask(api, ME)
    code = code_in(sent()[0])
    other, mine = (TestClient(api.app, client=(ip, 1)) for ip in ("8.8.8.8", "1.1.1.1"))
    for n in range(member._TRIES_PER_VISITOR):
        assert sign_in(other, f"{n}@example.com", "AAA-AAA").status_code == 403
    # Past the limit nothing is looked at: not even the right code, and no try is counted.
    for _ in range(member._CODE_TRIES):
        refused = sign_in(other, ME, code)
        assert refused.status_code == 429 and refused.headers["retry-after"]
    assert sign_in(mine, ME, code).status_code == 200
    # Only so many visitors are remembered.
    sign_in(TestClient(api.app, client=("9.9.9.9", 1)), ME, code)
    assert list(member._tried) == ["1.1.1.1", "9.9.9.9"]


def test_a_request_that_mails_nothing_leaves_the_code_as_it_is(
    api, on, smtp, people, memory_db
):
    """Or asking twice in a minute would end the code in the mail."""
    who = people[ME][0]
    ask(api, ME)
    code = code_in(sent()[0])
    assert sign_in(api, ME, "AAA-AAA").status_code == 403
    ask(api, ME)
    memory_db.refresh(who)
    assert len(sent()) == 1 and who.signin_tries == 1
    assert sign_in(api, ME, code).status_code == 200


def test_the_mail_is_sent_after_the_response(on, smtp, people, memory_db):
    background = BackgroundTasks()
    asked = Request({"type": "http", "client": None})
    out = member.request_code(member.EmailIn(email=ME), asked, background, memory_db)
    assert out.detail == member.CODE_ANSWER
    assert sent() == [] and len(background.tasks) == 1


def test_sign_out_everywhere_else_ends_a_waiting_code(api, on, smtp, people):
    who = people[ME][0]
    ask(api, ME)
    code = code_in(sent()[0])
    assert api.post("/api/member/token", headers=bearer(who)).status_code == 200
    assert sign_in(api, ME, code).status_code == 403
    # A browser that was just signed out can ask at once, within the minute.
    ask(api, ME)
    assert sign_in(api, ME, code_in(sent()[1])).status_code == 200


def test_a_closed_account_cannot_sign_in_with_a_code_from_before(
    api, on, smtp, people, memory_db
):
    who = people[ME][0]
    ask(api, ME)
    who.barred_at = utcnow()
    memory_db.commit()
    assert sign_in(api, ME, code_in(sent()[0])).status_code == 403


def test_a_change_of_address_ends_a_waiting_code(api, on, smtp, people):
    who = people[ME][0]
    ask(api, ME)
    change(api, who, NEW)
    code, link = sent()
    assert confirm(api, confirm_token(link)).status_code == 200
    for address in (ME, NEW):
        assert sign_in(api, address, code_in(code)).status_code == 403


def test_the_server_wide_cap_stops_the_mail_not_the_answer(
    api, on, smtp, people, monkeypatch
):
    monkeypatch.setattr(member, "_link_budget", common.Budget(1, 1))
    assert ask(api, ME).status_code == ask(api, OTHER).status_code == 202
    assert [m["To"] for m in sent()] == [ME]
    assert people[OTHER][0].signin_code is None


def test_only_an_email_recipient_can_be_mailed(api, on, smtp, people, memory_db):
    # A phone number is not an address, and an sms recipient that looks like one is not mailed.
    assert ask(api, PHONE).status_code == 422
    recipient_for(memory_db, "sms", "odd@example.com")
    memory_db.commit()
    assert ask(api, "odd@example.com").status_code == 404
    assert sent() == []


def test_without_smtp_no_code_is_made(api, on, people, memory_db, caplog):
    assert settings.smtp_host == ""
    with caplog.at_level("DEBUG"):
        assert ask(api, ME).json() == {"detail": member.CODE_ANSWER}
    memory_db.refresh(people[ME][0])
    assert people[ME][0].signin_code is None
    assert "SMTP is not configured" in caplog.text


def test_a_busy_database_does_not_use_up_the_code_of_the_minute(
    api, on, smtp, people, monkeypatch
):
    def busy(*args):
        raise OperationalError("UPDATE", None, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(member, "_write", busy)
        with pytest.raises(OperationalError):
            ask(api, ME)
    assert sent() == []
    assert ask(api, ME).status_code == 202
    assert [m["To"] for m in sent()] == [ME]


def test_a_failed_send_is_logged_without_the_code(
    api, on, smtp, people, memory_db, caplog
):
    who = people[ME][0]
    FakeSMTP.fail_login = True
    assert ask(api, ME).status_code == 202
    assert (
        '"Your OpenNight sign-in code" to m...@example.com was not sent' in caplog.text
    )
    memory_db.refresh(who)
    assert who.signin_code and who.signin_code not in caplog.text
    # A mail that failed does not use up the address's minute.
    FakeSMTP.fail_login = False
    ask(api, ME)
    assert [m["To"] for m in sent()] == [ME]


# ── Changing the email address ────────────────────────────────────────────────


def change(api, who, email):
    return api.post("/api/member/email", headers=bearer(who), json={"email": email})


def confirm(api, token):
    return api.post("/api/member/email/confirm", json={"token": token})


def confirm_token(msg) -> str:
    """The token in the link of a confirm mail."""
    return msg.get_content().split(f"{BASE}/account#confirm=")[1].split()[0]


def undo(api, token):
    return api.post("/api/member/email/undo", json={"token": token})


def undo_token(msg) -> str:
    """The token in the undo link of the notice to the old address."""
    return msg.get_content().split(f"{BASE}/account#undo=")[1].split()[0]


def moved(api, who) -> str:
    """Move *who* to NEW and confirm it; returns the undo token mailed to the old address."""
    change(api, who, NEW)
    assert confirm(api, confirm_token(sent()[-1])).status_code == 200
    return undo_token(sent()[-1])


def test_the_address_changes_only_when_the_new_address_confirms(
    api, on, smtp, people, memory_db
):
    who, place = people[ME]
    old = bearer(who)
    r = change(api, who, f" {NEW.upper()} ")
    assert r.status_code == 202 and r.json() == {"detail": member.EMAIL_ANSWER}

    # The link went to the new address only, and nothing has changed yet.
    (msg,) = sent()
    assert (
        msg["To"] == NEW and msg["Subject"] == "Confirm your new address for OpenNight"
    )
    assert who.manage_token not in msg.get_content() and ME not in msg.get_content()
    assert api.get("/api/member/me", headers=old).json()["address"] == ME
    memory_db.refresh(place)
    assert place.recipient == ME

    r = confirm(api, confirm_token(msg))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    new = {"Authorization": f"Bearer {r.json()['token']}"}

    # Links in the old mailbox stop working; the new token is the same member.
    assert api.get("/api/member/me", headers=old).status_code == 401
    me = api.get("/api/member/me", headers=new).json()
    assert me["address"] == NEW and [s["id"] for s in me["subscriptions"]] == [place.id]
    memory_db.refresh(place)
    assert (place.recipient, place.recipient_id) == (NEW, who.id)
    assert (who.pending_address, who.pending_token, who.pending_expires_at) == (
        None,
        None,
        None,
    )
    # Nobody else's rows moved.
    assert people[OTHER][1].recipient == OTHER and people[PHONE][1].recipient == PHONE

    # The old address is told, without the full new address, and gets the
    # undo link, which signs nobody in until its button is pressed.
    notice = sent()[-1]
    assert (
        notice["To"] == ME
        and notice["Subject"] == "Your OpenNight alerts moved to a new address"
    )
    assert "n...@example.com" in notice.get_content()
    assert NEW not in notice.get_content()
    assert notice.get_content().count("/account#") == 1
    assert undo_token(notice) == who.undo_token != who.manage_token
    assert who.undo_address == ME
    assert who.undo_expires_at - utcnow() > dt.timedelta(days=6, hours=23)

    # The link works once.  The confirm mail did not use the minute of the new
    # address's sign-in code.
    assert confirm(api, confirm_token(msg)).status_code == 404
    ask(api, NEW)
    assert sent()[-1]["To"] == NEW
    r = sign_in(api, NEW, code_in(sent()[-1]))
    again = {"Authorization": f"Bearer {r.json()['token']}"}
    for browser in (new, again):
        assert api.get("/api/member/me", headers=browser).json()["address"] == NEW


def test_an_expired_or_wrong_token_changes_nothing(api, on, smtp, people, memory_db):
    who, place = people[ME]
    change(api, who, NEW)
    token = confirm_token(sent()[0])
    assert who.pending_expires_at - utcnow() > dt.timedelta(hours=23, minutes=59)

    for wrong in ("not-a-token", "", who.manage_token):
        assert confirm(api, wrong).status_code == 404
    who.pending_expires_at = utcnow() - dt.timedelta(seconds=1)
    memory_db.commit()
    r = confirm(api, token)
    assert r.status_code == 404 and NEW not in r.text and ME not in r.text

    assert api.get("/api/member/me", headers=bearer(who)).json()["address"] == ME
    memory_db.refresh(place)
    assert place.recipient == ME and [m["To"] for m in sent()] == [NEW]


# ── Undoing the change from the old address ───────────────────────────────────


def test_the_old_address_can_undo_the_change(api, on, smtp, people, memory_db):
    who, place = people[ME]
    token = moved(api, who)
    at_new = bearer(who)
    assert api.get("/api/member/me", headers=at_new).json()["address"] == NEW

    r = undo(api, token)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    back = {"Authorization": f"Bearer {r.json()['token']}"}

    # The alerts are back, and the sign-in the other address was given is dead.
    assert api.get("/api/member/me", headers=at_new).status_code == 401
    assert api.get("/api/member/me", headers=back).json()["address"] == ME
    memory_db.refresh(place)
    assert (place.recipient, place.recipient_id) == (ME, who.id)
    assert (who.undo_address, who.undo_token, who.undo_expires_at) == (None,) * 3

    # The address that lost them is told, with no link of any kind.
    notice = sent()[-1]
    assert notice["To"] == NEW
    assert notice["Subject"] == "Your OpenNight alerts moved back to the old address"
    assert "m...@example.com" in notice.get_content()
    assert ME not in notice.get_content() and "/account" not in notice.get_content()

    # The link works once, and the member can change the address again.
    assert undo(api, token).status_code == 404
    assert api.post(
        "/api/member/email", headers=back, json={"email": "third@example.com"}
    ).json() == {"detail": member.EMAIL_ANSWER}
    assert sent()[-1]["To"] == "third@example.com"


def test_whoever_made_the_change_cannot_put_the_undo_out_of_reach(
    api, on, smtp, people
):
    """A second change, or "Sign out everywhere else", from the new address must leave the undo working."""
    who = people[ME][0]
    token = moved(api, who)
    before = len(sent())

    r = change(api, who, "third@example.com")
    assert r.status_code == 409 and "7 days" in r.json()["detail"]
    assert len(sent()) == before and who.pending_token is None
    assert api.post("/api/member/token", headers=bearer(who)).status_code == 200

    assert undo(api, token).status_code == 200
    assert who.address == ME


def test_a_change_of_address_ends_the_link_in_older_alerts(
    api, on, smtp, people, memory_db
):
    who, sub = people[ME]
    who.unsubscribe_token = "mailed-to-the-old"
    memory_db.commit()
    back = moved(api, who)
    memory_db.refresh(who)
    assert who.unsubscribe_token is None
    assert stop(api, "mailed-to-the-old").status_code == 204
    memory_db.refresh(sub)
    assert sub.active

    # And so does the undo, for alerts the other address got.
    who.unsubscribe_token = "mailed-to-the-new"
    memory_db.commit()
    assert undo(api, back).status_code == 200
    memory_db.refresh(who)
    assert who.unsubscribe_token is None


def test_an_expired_or_wrong_undo_token_changes_nothing(
    api, on, smtp, people, memory_db
):
    who = people[ME][0]
    token = moved(api, who)
    at_new = bearer(who)

    for wrong in ("not-a-token", "", who.manage_token, confirm_token(sent()[0])):
        assert undo(api, wrong).status_code == 404
    # Nor is it a confirm token.
    assert confirm(api, token).status_code == 404
    who.undo_expires_at = utcnow() - dt.timedelta(seconds=1)
    memory_db.commit()
    r = undo(api, token)
    assert r.status_code == 404 and NEW not in r.text and ME not in r.text
    assert api.get("/api/member/me", headers=at_new).json()["address"] == NEW

    # Once the undo has run out, the address can be changed again.
    assert change(api, who, "third@example.com").status_code == 202
    assert sent()[-1]["To"] == "third@example.com"


def test_an_undo_is_refused_when_the_old_address_is_someone_elses_now(
    api, on, smtp, people, memory_db
):
    who, place = people[ME]
    token = moved(api, who)
    # The host subscribed the old address again in the meantime.
    recipient_for(memory_db, "email", ME)
    memory_db.commit()

    r = undo(api, token)
    assert r.status_code == 409 and "already gets alerts" in r.json()["detail"]
    memory_db.refresh(place)
    assert (who.address, place.recipient) == (NEW, NEW)
    assert api.get("/api/member/me", headers=bearer(who)).status_code == 200


# ── Two requests at once ──────────────────────────────────────────────────────
#
# A request checks its token and then writes, and another request can finish in
# between.  These run the steps by hand, one session per request on a file
# database, as the server has; the `api` fixture shares one session.


@pytest.fixture
def sessions(tmp_path, on, smtp):
    """A session factory on a database where ME is an email recipient."""
    engine = create_engine(f"sqlite:///{tmp_path / 'member.db'}")
    Base.metadata.create_all(engine)
    make = sessionmaker(bind=engine)
    with make() as db:
        recipient_for(db, "email", ME)
        db.commit()
    yield make
    engine.dispose()


def stored(sessions) -> Recipient:
    """The one recipient as the database has it now."""
    with sessions() as db:
        return db.query(Recipient).one()


def signed_in(db, token) -> Recipient:
    """The first step of a signed-in request: the token check."""
    return member.require_member(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db
    )


def a_browser(sessions) -> str:
    """Sign ME in on one more browser; returns its token."""
    with sessions() as db:
        return signed(db.query(Recipient).one())


def ask_change(db, who, email):
    return member.request_email_change(
        member.EmailIn(email=email), BackgroundTasks(), who, db
    )


def press(route, sessions, token) -> str:
    """Confirm or undo with *token*; returns the new sign-in token."""
    with sessions() as db:
        return route(member.ConfirmRequest(token=token), BackgroundTasks(), db).token


def status(call, *args) -> int:
    with pytest.raises(HTTPException) as refused:
        call(*args)
    return refused.value.status_code


def test_a_new_link_checked_before_an_undo_cannot_write_after_it(sessions):
    with sessions() as db:
        ask_change(db, signed_in(db, a_browser(sessions)), NEW)
    at_new = press(member.confirm_email, sessions, stored(sessions).pending_token)

    # "Sign out everywhere else" from the new address passes its token check...
    with sessions() as in_flight:
        who = signed_in(in_flight, at_new)
        # ...the old mailbox undoes the change...
        back = press(member.undo_email, sessions, stored(sessions).undo_token)
        # ...and then its handler runs.
        assert status(member.replace_token, who, in_flight) == 401

    with sessions() as db:
        assert signed_in(db, back).address == ME
        assert db.query(SignIn).count() == 1


def test_a_change_checked_before_the_confirm_cannot_write_after_it(sessions):
    """Or the confirm after next would point the undo at another address."""
    token = a_browser(sessions)
    with sessions() as db:
        ask_change(db, signed_in(db, token), NEW)

    with sessions() as in_flight:
        who = signed_in(in_flight, token)
        press(member.confirm_email, sessions, stored(sessions).pending_token)
        assert status(ask_change, in_flight, who, "third@example.com") == 401

    row = stored(sessions)
    assert (row.address, row.undo_address, row.pending_token) == (NEW, ME, None)


def test_a_confirm_overtaken_by_a_new_link_changes_nothing(sessions):
    token = a_browser(sessions)
    with sessions() as db:
        ask_change(db, signed_in(db, token), NEW)

    with sessions() as confirming:
        # The confirm has found the row by its token...
        who = confirming.query(Recipient).one()
        # ..."Sign out everywhere else" cancels the change...
        with sessions() as db:
            newest = member.replace_token(signed_in(db, token), db).token
        # ...and then the confirm writes.
        assert status(member._move, confirming, who, NEW, member._NO_UNDO) == 404

    with sessions() as db:
        assert signed_in(db, newest).address == ME
        assert db.query(SignIn).count() == 1


def test_an_address_that_already_gets_alerts_is_refused_at_the_confirm(
    api, on, smtp, people, memory_db
):
    who, place = people[ME]
    old = bearer(who)
    free, taken = change(api, who, NEW), change(api, who, OTHER)
    # The request does not say which one belongs to a member: both are mailed.
    assert free.status_code == taken.status_code == 202
    assert free.json() == taken.json() and free.headers == taken.headers
    assert [m["To"] for m in sent()] == [NEW, OTHER]

    r = confirm(api, confirm_token(sent()[1]))
    assert r.status_code == 409 and "already gets alerts" in r.json()["detail"]
    for row in (who, place, *people[OTHER]):
        memory_db.refresh(row)
    assert (who.address, place.recipient) == (ME, ME)
    assert (people[OTHER][0].address, people[OTHER][1].recipient) == (OTHER, OTHER)
    assert api.get("/api/member/me", headers=old).status_code == 200
    assert [m["To"] for m in sent()] == [NEW, OTHER]  # no notice

    # A second request replaced the first: only the newest link can confirm.
    assert confirm(api, confirm_token(sent()[0])).status_code == 404


def test_a_reply_from_the_new_address_labels_the_same_alert(
    api, on, smtp, people, memory_db
):
    who, place = people[ME]
    alert = AlertLog(subscription_id=place.id, checked_at=utcnow(), alerted=True)
    theirs = AlertLog(
        subscription_id=people[OTHER][1].id, checked_at=utcnow(), alerted=True
    )
    memory_db.add_all([alert, theirs])
    memory_db.commit()

    def reply(sender, text):
        """A reply as the mailbox poller hands it over; returns the sender's labels."""
        msg = EmailMessage()
        msg["From"] = sender
        msg["Authentication-Results"] = (
            f"mx; dmarc=pass header.from={sender.partition('@')[2]}"
        )
        msg.set_content(text)
        inbox._process_email_reply(memory_db, msg, sender)
        return memory_db.query(Observation).filter_by(recipient=sender).all()

    (before,) = reply(ME, "Y")
    (other,) = reply(OTHER, "Y")
    change(api, who, NEW)
    assert confirm(api, confirm_token(sent()[0])).status_code == 200

    # The reply finds the subscription by the new address, and replaces the
    # answer given from the old one instead of adding a second label.
    (after,) = reply(NEW, "N, clouds")
    assert after.id == before.id and after.saw_aurora is False
    assert (after.subscription_id, after.alert_log_id) == (place.id, alert.id)
    # Someone else's label did not move.
    memory_db.refresh(other)
    assert (other.recipient, other.alert_log_id) == (OTHER, theirs.id)


def test_a_confirm_mail_goes_once_an_hour_per_member_and_address(api, on, smtp, people):
    who, other = people[ME][0], people[OTHER][0]
    # The second request mails nothing and leaves the mailed link working.
    change(api, who, NEW)
    assert change(api, who, NEW).json() == {"detail": member.EMAIL_ANSWER}
    assert [m["To"] for m in sent()] == [NEW]
    # Another member's hour is their own.
    change(api, other, NEW)
    assert [m["To"] for m in sent()] == [NEW, NEW]
    assert confirm(api, confirm_token(sent()[0])).status_code == 200


@pytest.mark.parametrize("ended_by", ["sign-out", "another address", "undo"])
def test_a_confirm_link_that_no_longer_works_does_not_hold_up_the_next(
    api, on, smtp, people, ended_by
):
    who = people[ME][0]
    if ended_by == "undo":
        assert undo(api, moved(api, who)).status_code == 200
    else:
        change(api, who, NEW)
        if ended_by == "sign-out":
            api.post("/api/member/token", headers=bearer(who))
        else:
            change(api, who, "third@example.com")
    before = len(sent())

    assert change(api, who, NEW).json() == {"detail": member.EMAIL_ANSWER}
    assert [m["To"] for m in sent()[before:]] == [NEW]
    assert confirm(api, confirm_token(sent()[-1])).status_code == 200
    assert who.address == NEW


def test_a_change_request_cannot_show_who_is_a_member(
    api, on, smtp, people, monkeypatch
):
    """The confirm mail must not share its limit with the address's sign-in code."""
    # More mails than the server sends in a minute; the cap has its own test.
    monkeypatch.setattr(member, "_link_budget", common.Budget(100, 100))
    who = people[ME][0]
    change(api, who, NEW)
    first = confirm_token(sent()[0])
    for address in (OTHER, "stranger@example.com"):
        # Only a member's address is mailed a sign-in code...
        ask(api, address)
        before = len(sent())
        # ...but the change request mails both, and replaces the first token.
        change(api, who, address)
        assert [m["To"] for m in sent()[before:]] == [address]
        assert confirm(api, first).status_code == 404
        first = confirm_token(sent()[-1])
    # And nobody can use up the minute of a member's sign-in code.
    before = len(sent())
    ask(api, NEW)  # not a member: nothing
    change(api, people[OTHER][0], ME)
    ask(api, ME)
    assert [m["Subject"] for m in sent()[before:]] == [
        "Confirm your new address for OpenNight",
        "Your OpenNight sign-in code",
    ]


def test_confirm_mails_count_against_the_server_wide_cap(
    api, on, smtp, people, monkeypatch
):
    monkeypatch.setattr(member, "_link_budget", common.Budget(1, 1))
    who = people[ME][0]
    change(api, who, "a@example.com")
    assert change(api, who, "b@example.com").status_code == 202
    assert ask(api, OTHER).status_code == 202
    assert [m["To"] for m in sent()] == ["a@example.com"]
    assert who.pending_address == "a@example.com"


def test_one_member_cannot_use_up_the_mails_of_everyone(
    api, on, smtp, people, clock, monkeypatch
):
    monkeypatch.setattr(member, "_link_budget", common.Budget(100, 11))
    who = people[ME][0]
    # Taking turns, each request ends the link before it.
    turns = ("a@example.com", "b@example.com")
    for i in range(10):
        assert change(api, who, turns[i % 2]).status_code == 202
        clock[0] += 61
    assert len(sent()) == 10
    r = change(api, who, turns[0])
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 60
    # A new sign-in token is the same member, and the last link still works.
    assert len(sent()) == 10 and who.pending_address == turns[1]
    api.post("/api/member/token", headers=bearer(who))
    assert change(api, who, turns[0]).status_code == 429
    assert len(sent()) == 10

    ask(api, OTHER)
    assert [m["To"] for m in sent()[10:]] == [OTHER]


def test_a_failed_confirm_mail_does_not_use_up_the_hour(api, on, smtp, people):
    FakeSMTP.fail_login = True
    change(api, people[ME][0], NEW)
    FakeSMTP.fail_login = False
    change(api, people[ME][0], NEW)
    assert [m["To"] for m in sent()] == [NEW]


def test_a_new_link_cancels_a_waiting_change(api, on, smtp, people):
    """Whoever was signed in may have asked for the change."""
    who = people[ME][0]
    change(api, who, NEW)
    api.post("/api/member/token", headers=bearer(who))
    assert confirm(api, confirm_token(sent()[0])).status_code == 404
    assert who.address == ME


def test_without_smtp_no_change_is_started_or_logged(api, on, people, caplog):
    who = people[ME][0]
    with caplog.at_level("DEBUG"):
        assert change(api, who, NEW).json() == {"detail": member.EMAIL_ANSWER}
    assert who.pending_token is None and "SMTP is not configured" in caplog.text
    assert "confirm=" not in caplog.text


def test_only_an_email_member_can_change_to_another_plain_address(
    api, on, smtp, people
):
    who = people[ME][0]
    assert change(api, people[PHONE][0], NEW).status_code == 409
    assert change(api, who, PHONE).status_code == 422
    assert change(api, who, f"Me <{NEW}>").status_code == 422
    r = change(api, who, ME.upper())
    assert (
        r.status_code == 422 and r.json()["detail"] == "That is already your address."
    )
    assert sent() == [] and who.pending_token is None


# ── The page ──────────────────────────────────────────────────────────────────


def test_the_page_holds_no_data_and_sends_no_referrer(api, on, people):
    r = api.get("/account")
    assert r.status_code == 200 and "/static/account.js" in r.text
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
    assert r.headers["x-frame-options"] == "DENY"
    assert OTHER not in r.text and "Logan" not in r.text


def test_the_page_of_all_observations_is_served_like_the_member_page(api, on, people):
    r = api.get("/account/observations")
    assert r.status_code == 200 and "/static/observations.js" in r.text
    assert "unpkg.com" not in r.text  # the table needs no map library
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
    assert r.headers["x-frame-options"] == "DENY"
    assert OTHER not in r.text and "Logan" not in r.text
    # Its script signs in with the token /account stored, in a header only.
    js = api.get("/static/observations.js").text
    assert '"aurora-member-token"' in api.get("/static/account.js").text
    assert '"aurora-member-token"' in js and '"Bearer " + token' in js
    # The list, and a report's photo.
    assert js.count("/api/member/observations") == 2
    assert "document.cookie" not in js and "?token" not in js
    # A photo is shrunk here to what the server takes, and sent with the token.
    assert r.text.index("/static/photo.js") < r.text.index("/static/observations.js")
    shrink = api.get("/static/photo.js").text
    assert f"var PHOTO_BYTES = {member._PHOTO_BYTES};" in shrink
    assert f"{photos._SIDE} / Math.max(pic.width, pic.height)" in shrink
    assert "shrinkPhoto(file, 0.8)" in js
    assert '"/api/member/observations/" + o.id + path' in js
    assert 'canvas.toBlob(done, "image/jpeg", quality)' in shrink
    assert 'id="photo-file"' in r.text and 'accept="image/*"' in r.text
    # The file box is inside its label, which is drawn as a button.
    assert '<label class="btn file-btn"><span id="photo-label">' in r.text
    # Sharing it is a box to tick; the line under it says the tick agrees to the rules.
    assert 'id="photo-public"' in r.text and "photo rules" in r.text
    # What sharing shows, and the rules, open from the word "rules" in that line.
    assert (
        'By ticking the box above you agree to the <button type="button" class="linklike" id="share-about-open">rules</button>.'
        in r.text
    )
    assert '<dialog id="share-about"' in r.text
    assert '$("share-about").showModal()' in js
    # Both pop-ups close from an X at the top and by a click outside them, and
    # the header goes straight back to the dashboard as well as to the alerts.
    assert r.text.count('<button class="x" aria-label="Close">') == 2
    assert '$("share-about").addEventListener("click", closeOutside);' in js
    # But not the report's while it is being corrected.
    assert 'if ($("edit").hidden) closeOutside.call(this, e);' in js
    assert "function closeOutside" not in js  # nav.js has the one copy
    assert '<a href="/">Aurora</a>' in r.text
    assert "JSON.stringify({ agree: true })" in js
    # What was seen is named in the report form's words, and the form links here.
    form = api.get("/static/account.html").text
    for label in (
        "Saw nothing",
        "Only the camera saw it",
        "Faint, by eye",
        "Plain glow, easy to see",
        "Rays, pillars or movement",
    ):
        assert f'"{label}"' in js and f">{label}</option>" in form
    for value, label in (
        ("clear", "Clear"),
        ("partly", "Partly cloudy"),
        ("cloudy", "Cloudy"),
    ):
        assert f'{value}: "{label}"' in js
        assert f'<option value="{value}">{label}</option>' in form
    assert "CLOUDS[o.clouds]" in js
    sent = api.get("/static/account.js").text
    assert 'clouds: sky === "unsure" ? undefined : sky,' in sent
    assert 'var sky = $("report-clouds").value;' in sent
    assert 'value="unsure"' in form
    assert 'href="/account/observations"' in form
    # A dot on the member page's map links to its rows here, by the same key.
    key = 'o.lat.toFixed(3) + "," + o.lon.toFixed(3)'
    assert key in js and key in api.get("/static/account.js").text
    assert 'href="#">Show all' in r.text and '"hashchange"' in js
    assert "location.hash" in js and '"/account/observations#" + p.key' in (
        api.get("/static/account.js").text
    )


def test_the_script_sends_the_token_in_a_header_and_can_forget_it(api):
    js = api.get("/static/account.js").text
    assert '"Bearer " + token' in js
    assert "localStorage.setItem(KEY" in js and "localStorage.removeItem(KEY)" in js
    # Signing in is two forms: the address, then the code that was mailed.
    page = api.get("/static/account.html").text
    assert 'id="code-form"' in page and 'id="signin-form" hidden' in page
    assert 'autocomplete="one-time-code"' in page
    assert js.count("/api/member/code") == js.count("/api/member/signin") == 1
    # The button of each is off until its request is answered, whatever the answer.
    for form, after in (("code-form", "signin-form"), ("signin-form", "place-form")):
        code = js.split(f'$("{form}").addEventListener')[1].split(f'$("{after}")')[0]
        assert code.index("button.disabled = true;") < code.index("api(")
        assert code.rstrip().endswith(
            ".then(function () { button.disabled = false; });\n  });"
        )
    assert page.count('class="btn main" autocomplete="off">') == 2
    # What follows # is never taken as a token: a sign-in link from before opens nothing.
    assert "load(hash" not in js and "keep(d.token)" in js
    # The link to a new address shows a button; only the button posts the token.
    assert '"confirm="' in js and js.count("/api/member/email/confirm") == 1
    assert '"undo="' in js and js.count("/api/member/email/undo") == 1
    assert 'id="confirm-yes"' in api.get("/static/account.html").text
    # A report is posted from the form and the map reads them all; a note is
    # untrusted text.
    assert js.count("/api/member/observations") == 2 and "innerHTML" not in js
    # The map: Leaflet pinned as on the dashboard, a pop-up of nodes, and a
    # referrer for the tiles, which the page's own header would withhold.
    page = api.get("/static/account.html").text
    assert "leaflet@1.9.4" in page and page.count("integrity=") == 2
    assert 'id="places-map"' in page and 'id="dot-color"' in page
    assert 'referrerPolicy: "origin"' in js and ".bindPopup(box)" in js
    # Leaflet inserts a string as HTML: the one pop-up is built from nodes.
    assert 'var box = el("div");' in js
    assert js.count("bindPopup(") == 1 and "bindTooltip" not in js
    # A place's ring on the map opens its settings in the list.
    assert 'item.id = "place-" + sub.id;' in js and '$("place-" + s.id)' in js
    # Leaflet first draws the layers in the order they joined the map: rings on top.
    assert js.index("dots = L.layerGroup()") < js.index("rings = L.layerGroup()")
    for value in ("saw", "when"):
        assert f'<option value="{value}">' in page and f"{value}: {{" in js
    # The map forgets a member who signs out, and drops an answer that comes
    # back for another token.
    assert js.count("forget();") == 1 and "if (token !== asked) return;" in js
    # The page's own script runs before the one from the CDN.
    assert page.index("/static/account.js") < page.index("leaflet.js")
    assert '"Somewhere else"' in js and "location:" in js
    assert 'id="report-form"' in page
    # Its photo is shrunk as on the table page, and goes to the report just saved.
    assert 'id="report-photo" accept="image/*"' in page
    assert page.index("/static/photo.js") < page.index("/static/account.js")
    assert 'api("PUT", saved.location + "/photo", blob)' in js
    # It can be shown to everyone from the form too, under the same rules, word for word.
    assert 'id="report-public"' in page
    assert 'api("PUT", saved.location + "/photo/public", { agree: true })' in js
    rules = re.compile(r'<dialog id="share-about".*?</dialog>', re.S)
    table = api.get("/static/observations.html").text
    assert rules.findall(page) == rules.findall(table) != []
    # The box counts only while it shows, and the button that sends is the one
    # switched off while it does: the "rules" button comes before it.
    assert 'share = !$("report-share").hidden && ' in js
    form = page[page.index('id="report-form"') :]
    assert form.index('id="share-about-open"') < form.index('type="submit"')
    assert """ev.target.querySelector('button[type="submit"]')""" in js
    # A new report starts empty, with the place to be chosen again.
    assert '$("report-form").reset();' in js and "ask.defaultSelected = true" in js
    # The token never goes into a URL or a cookie.
    assert "document.cookie" not in js and "?token" not in js
    # The drive limit the slider ends at is the one the server accepts.
    assert f"sub.max_drive_minutes, {lattice.MAX_DRIVE_MINUTES}, 15," in js
    assert "sub.sighting_km, 500, 50," in js and "sighting_km: Math.round(v)" in js


# As much of a page as account.js touches on its way to the report form, signed
# in, and a server that answers a POST only when the test says so.
_ACCOUNT_PAGE = """
const els = {}, posts = [];
class El {
  constructor() { this.on = {}; this.attrs = {}; this.children = []; this.files = []; this.style = { setProperty() {} }; this.classList = { add() {} }; this.value = this.textContent = ""; }
  addEventListener(type, f) { (this.on[type] = this.on[type] || []).push(f); }
  fire(type) {
    const ev = { target: this, stopped: false, preventDefault() { ev.stopped = true; } };
    (this.on[type] || []).forEach(f => f(ev));
    return ev;
  }
  appendChild(child) { this.children.push(child); return child; }
  get firstChild() { return this.children[0]; }
  querySelectorAll() { return []; }
  prepend() {} focus() {} scrollIntoView() { this.shown = true; } reportValidity() { return true; }
  setAttribute(name, value) { this.attrs[name] = value; }
  reset() { this.resets = (this.resets || 0) + 1; }
  querySelector() { return this.button = this.button || new El(); }
  get parentNode() { return this.parent = this.parent || new El(); }
  showModal() { this.open = true; }
  // As a browser does it: the close event comes after the call.
  close() { if (this.open) { this.open = false; setTimeout(() => this.fire("close")); } }
}
const $ = id => els[id] = els[id] || new El();
globalThis.window = globalThis;
window.top = window.self = window;
window.addEventListener = () => {};
globalThis.closeOutside = () => {};  // nav.js
globalThis.location = { hash: "", pathname: "/account" };
globalThis.localStorage = { getItem: () => "token", setItem() {}, removeItem() {} };
globalThis.document = { getElementById: $, createElement: () => new El(), querySelector: () => null, readyState: "complete" };
globalThis.fetch = (path, opts) => new Promise(resolve => {
  const answer = (status, body) => resolve({ status, ok: status < 300,
    json: async () => body, headers: { get: () => "/api/member/observations/7" } });
  if (opts.method === "POST") posts.push(answer);
  else answer(200, path === "/api/member/me" ? { subscriptions: [], alerted_sites: [] } : []);
});
const tick = () => new Promise(done => setTimeout(done, 5));
const dialog = () => $("report-dialog"), form = () => $("report-form");
const state = () => ({ open: dialog().open, send: form().button.disabled,
  cancel: $("report-cancel").disabled, problem: $("report-problem").textContent,
  message: $("message").textContent, resets: form().resets || 0 });
// A fresh page with a report sent and not yet answered.
async function sending() {
  for (const id in els) delete els[id];
  new Function(ACCOUNT_JS)();
  await tick();
  $("report-open").fire("click");
  $("report-when").value = "2026-12-24T22:30";
  $("report-place").value = "other";
  $("report-saw").value = "y3";
  form().fire("submit");
  await tick();
}
// A second Esc closes a pop-up whatever "cancel" was told; then the next form is opened.
async function next() {
  dialog().close();
  await tick();
  $("report-open").fire("click");
}
"""


def test_the_answer_to_a_report_leaves_a_form_opened_after_it_alone():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
(async () => {
  const out = {};
  await sending();
  out.sending = [state(), dialog().fire("cancel").stopped];
  posts.pop()(409, { detail: "Not saved." });
  await tick();
  out.refused = [state(), dialog().fire("cancel").stopped];

  await sending();
  await next();
  out.next = state();
  posts.pop()(201, []);
  await tick();
  out.saved = state();

  await sending();
  await next();
  posts.pop()(409, { detail: "Not saved." });
  await tick();
  out.refused_later = state();
  console.log(JSON.stringify(out));
})();
"""
    )
    here = {"open": True, "send": True, "cancel": True, "message": "", "resets": 0}
    # While it is sent the form says so, and "Cancel" and the first Esc are off.
    assert seen["sending"] == [here | {"problem": "Sending…"}, True]
    # A refusal shows in the form that sent it, which can be sent again or left.
    free = {"send": False, "cancel": False}
    assert seen["refused"] == [here | free | {"problem": "Not saved."}, False]
    # A form opened after the first one was closed: emptied once, by that close.
    later = here | {"problem": "", "resets": 1}
    assert seen["next"] == later
    # The answer neither closes it nor empties it, and a refusal is not written in it.
    assert seen["saved"] == later | free | {"message": "Reported. Thank you."}
    assert seen["refused_later"] == later | free | {"message": "Not saved."}


def test_each_card_of_my_sky_has_its_own_job():
    page = (common.STATIC_DIR / "account.html").read_text()
    places = page[page.index("<h1>My places") : page.index('id="channels"')]
    channels = page[page.index('id="channels"') : page.index('id="seen"')]
    seen = page[page.index('id="seen"') : page.index('id="report-dialog"')]
    for card, ids in (
        (places, ("place-add", "place-form", "places", "pause")),
        # One address is where the mail goes and how a member signs in.
        (channels, ("app-channel", "change-email", "sign-out", "new-link")),
        (seen, ("report-open", "dot-key", "no-reports")),
    ):
        for id_ in ids:
            assert f'id="{id_}"' in card, id_
            assert page.count(f'id="{id_}"') == 1, id_
    # The table has reports the map may not show: it is not hidden with the key.
    assert "/account/observations" in seen[seen.index('id="no-reports"') :]


def test_the_box_to_add_a_place_opens_from_its_button():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const home = { id: 1, address: "Logan, UT", nickname: null, lat: 41.7, lon: -111.8, active: true, threshold: 30, email: true, notify: false };
let mine = [];
globalThis.fetch = async (path, opts) => {
  if (path === "/api/member/subscriptions") mine = [home];
  const body = path === "/api/member/observations" ? []
    : { address: "me@example.com", subscriptions: mine, alerted_sites: [], push_key: null, has_device: false };
  return { status: 200, ok: true, headers: { get: () => null }, json: async () => body };
};
const open = () => !$("place-form").hidden;
(async () => {
  const out = {};
  $("place-form").hidden = true;  // as in the page
  new Function(ACCOUNT_JS)();
  await tick();
  out.no_places = open();
  $("place-name").value = "Logan, UT";
  $("place-form").fire("submit");
  await tick();
  out.added = open();
  out.answer = [$("message").textContent.slice(0, 15), $("message").shown];
  $("place-add").fire("click");
  out.pressed = open();
  $("place-add").fire("click");
  out.pressed_again = open();
  console.log(JSON.stringify(out));
})();
"""
    )
    # With no place yet there is nothing else to do here, so it is open.
    assert seen == {
        "no_places": True,
        "added": False,
        # On a phone the line can be out of view from where the button is.
        "answer": ["Added Logan, UT", True],
        "pressed": True,
        "pressed_again": False,
    }


def test_the_report_form_fills_in_where_the_device_is():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const mine = [{ id: 3, address: "Logan, UT", nickname: "Home", lat: 41.7, lon: -111.8, threshold: 30, active: true },
  { id: 4, address: "Barn", lat: 41.703, lon: -111.8, threshold: 30, active: false }];
const sent = [];
let sites = [];
globalThis.fetch = async (path, opts) => {
  if (opts.method === "POST") sent.push(JSON.parse(opts.body));
  return { status: 200, ok: true, headers: { get: () => null },
    json: async () => path === "/api/member/me" ? { subscriptions: mine, alerted_sites: sites } : [] };
};
let asks = [];
window.isSecureContext = true;
const device = geolocation => Object.defineProperty(globalThis, "navigator",
  { configurable: true, value: { userAgent: "x", geolocation } });
device({ getCurrentPosition: (ok, no) => asks.push({ ok, no }) });
const open = async () => { for (const id in els) delete els[id]; new Function(ACCOUNT_JS)(); await tick(); };
const now = () => ({ place: $("report-place").value, typed: $("report-other").value, note: $("report-here-note").textContent });
const at = (latitude, longitude, accuracy) => ({ coords: { latitude, longitude, accuracy } });
const ask = answer => { $("report-here").fire("click"); answer(asks.pop()); return now(); };
(async () => {
  const out = {};
  await open();
  out.opened = [asks.length, $("report-here").hidden];
  out.home = ask(a => a.ok(at(41.7011, -111.8004, 12)));
  $("report-place").value = "";
  out.rough_at_home = ask(a => a.ok(at(41.7, -111.8, 900)));
  out.town_only = ask(a => a.ok(at(41.7, -111.8, 25000)));
  $("report-place").value = "";
  out.refused = ask(a => a.no({ code: 1 }));
  out.not_found = ask(a => a.no({ code: 3 }));
  // The person chose meanwhile: the late answer changes nothing.
  $("report-here").fire("click");
  $("report-place").value = "s4";
  $("report-place").fire("change");
  asks.pop().ok(at(46.78, -92.1, 12));
  out.late = now();
  // So does one after a place was typed or picked, after a send and after "Cancel".
  const late = async act => {
    $("report-here").fire("click");
    await act();
    asks.pop().ok(at(46.78, -92.1, 12));
    return now();
  };
  const other = $("report-other");
  $("report-place").value = "other";
  out.typed = await late(() => { other.value = "Snowville"; other.fire("input"); });
  out.picked = await late(() => { other.value = "Snowville, UT"; other.fire("place"); });
  other.value = "";
  $("report-place").value = "";
  $("report-when").value = "2026-12-24T22:30";
  $("report-saw").value = "y2";
  $("report-open").fire("click");
  out.cancelled = await late(async () => { $("report-cancel").fire("click"); await tick(); });
  out.was_sent = await late(() => { $("report-place").value = "s4"; $("report-form").fire("submit"); });
  await tick();
  out.away = ask(a => a.ok(at(46.781234, -92.105678, 12)));
  out.rough_away = ask(a => a.ok(at(46.781234, -92.105678, 2000)));
  $("report-when").value = "2026-12-24T22:30";
  $("report-saw").value = "y2";
  $("report-form").fire("submit");
  await tick();
  out.sent = sent.pop();
  // With an alert's site in the list, the note says to choose that.
  sites = [{ id: 9, place: "Snowville", sent_at: "2026-12-24T05:00:00Z", timezone: "UTC" }];
  await open();
  out.with_a_site = ask(a => a.ok(at(46.78, -92.1, 12)));
  window.isSecureContext = false;
  await open();
  out.on_http = $("report-here").hidden;
  window.isSecureContext = true;
  device(undefined);
  await open();
  out.without = $("report-here").hidden;
  console.log(JSON.stringify(out));
})();
"""
    )
    # Nothing is asked of the device before the press.
    assert seen["opened"] == [0, False]
    change = " If you looked from somewhere else, change it."
    # The nearest of my places, by the name I gave it.
    assert (seen["home"]["place"], seen["home"]["note"]) == (
        "s3",
        "You are at Home." + change,
    )
    # Not sure enough to say which place it is: nothing is filled in.
    assert seen["rough_at_home"] == {
        "place": "",
        "typed": "",
        "note": "Your device knows its location only to about 900 m. If you are at "
        "Home or Barn, choose it in the list. Else type the place.",
    }
    assert seen["rough_away"]["note"] == "Your location, to about 2 km." + change
    assert "only to about 25 km" in seen["town_only"]["note"]
    assert seen["refused"]["place"] == ""
    assert seen["refused"]["note"].startswith("Your location was not shared.")
    assert seen["not_found"]["note"].startswith("Your device did not find")
    assert (seen["late"]["place"], seen["late"]["note"]) == ("s4", "")
    assert seen["typed"] == {"place": "other", "typed": "Snowville", "note": ""}
    assert seen["picked"] == {"place": "other", "typed": "Snowville, UT", "note": ""}
    assert seen["cancelled"]["place"] != "other" and seen["cancelled"]["note"] == ""
    assert (seen["was_sent"]["place"], seen["was_sent"]["note"]) == ("s4", "")
    assert "If an alert sent you here" in seen["with_a_site"]["note"]
    assert seen["on_http"] is True
    assert seen["away"]["typed"] == "46.781, -92.106"
    assert seen["sent"]["location"] == "46.781, -92.106"
    assert seen["sent"]["spot"] == {"lat": 46.781, "lon": -92.106}
    assert "subscription_id" not in seen["sent"]
    assert seen["without"] is True


def test_a_click_on_a_place_on_the_map_opens_its_settings():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
// What Leaflet draws, in order; a layer that is cleared drops its own.
let drawn = [];
const layer = () => {
  const l = { addTo: () => l, clearLayers() { drawn = drawn.filter(m => m.layer !== l); } };
  return l;
};
globalThis.L = {
  map: () => ({ invalidateSize() {}, fitBounds() {}, closePopup() {} }),
  control: { zoom: layer }, tileLayer: layer, layerGroup: layer,
  latLngBounds: () => ({ pad() {} }),
  circleMarker: (at, look) => ({ look, bindPopup(make) { this.make = make; return this; },
    get box() { return this.made = this.made || this.make(); },
    addTo(l) { this.layer = l; drawn.push(this); return this; },
    on(type, f) { this[type] = f; return this; } }),
};
window.matchMedia = () => ({ matches: true });
El.prototype.style = { setProperty() {} };
El.prototype.appendChild = function (child) { (this.children = this.children || []).push(child); return child; };
// The page's elements are found by the id the script gives them.
const made = [];
document.createElement = () => { const e = new El(); e.scrollIntoView = () => { e.shown = true; }; made.push(e); return e; };
document.getElementById = id => made.find(e => e.id === id) || $(id);
const place = (id, lat) => ({ id, lat, lon: -92.1, address: "Place " + id, threshold: 30,
  max_drive_minutes: null, sighting_km: null, active: true, score: 0 });
const report = lat => ({ lat, lon: -92.1, place: "Report", timezone: "UTC",
  observed_at: "2026-12-24T05:00:00Z", saw_aurora: true, intensity: 3 });
let host = false, added = null;
const mine = [place(1, 45.93), Object.assign(place(2, 46.5), { nickname: "Home" })];
let refuse = false;
globalThis.fetch = async (path, opts) => opts.method === "PATCH"
  ? { status: refuse ? 422 : 200, ok: !refuse, headers: { get: () => null },
      json: async () => refuse ? { detail: "No." } : Object.assign({}, mine[0], { nickname: JSON.parse(opts.body).nickname.trim() }) }
  : ({ status: 200, ok: true, headers: { get: () => null },
  json: async () => path === "/api/member/me" || (opts.method === "POST" && (added = JSON.parse(opts.body)) && mine.push(Object.assign(place(3, 45.97), added)))
    ? { subscriptions: mine, alerted_sites: [], is_admin: host }
    : [report(45.93), report(45.97)] });
// Of each slider and its box, in the order of a place's settings.
const lowest = () => made.filter(e => e.type === "range" || e.type === "number").map(e => e.min);
(async () => {
  $("dot-color").value = "saw";
  new Function(ACCOUNT_JS)();
  await tick();
  const order = () => drawn.map(m => m.look.className);
  const out = { order: order() };
  $("dot-color").fire("change");
  out.recolored = order();
  const item = id => made.find(e => e.id === "place-" + id);
  const rings = drawn.filter(m => m.look.className === "my-place");
  out.seen_through = rings.map(m => m.look.fillOpacity);
  out.boxes = rings.map(m => [m.box.textContent].concat((m.box.children || []).map(c => c.textContent)));
  rings[1].click();
  out.open = [1, 2].map(id => [item(id).open, !!item(id).shown]);
  out.lowest = lowest();
  // A dot where I have no place can be named, and is then one of my places.
  const naming = () => drawn.map(m => (m.make().children || []).find(c => c.className === "naming"));
  out.can_be_named = naming().map(f => !!f);
  const form = naming()[1];
  form.children[0].value = " Boat landing ";
  form.fire("submit");
  await tick();
  out.added = added;
  out.named = naming().filter(f => f).length;
  out.dot = drawn[1].box.children[0].textContent;
  // A new nickname: in the list for a report and on the ring, without a reload.
  const option = new El();
  document.querySelector = q => q.includes('"s1"') ? option : null;
  const nick = made.filter(e => e.placeholder === "Home")[0];
  nick.value = " Cabin ";
  nick.fire("change");
  await tick();
  out.renamed = [option.textContent, nick.value, drawn.find(m => m.look.className === "my-place").make().children[0].textContent];
  refuse = true;
  nick.value = "Refused";
  nick.fire("change");
  await tick();
  out.refused = nick.value;
  refuse = false;
  document.querySelector = () => null;
  mine[0].nickname = null;
  mine.pop();
  made.length = 0;
  host = true;
  new Function(ACCOUNT_JS)();
  await tick();
  out.lowest_for_the_host = lowest();
  console.log(JSON.stringify(out));
})();
"""
    )
    # The rings stay over the dots, or a report made at a place would take its click.
    assert seen["order"] == ["obs-dot r5"] * 2 + ["my-place"] * 2
    assert seen["recolored"] == seen["order"]
    assert seen["open"] == [[False, False], [True, True]]
    # The dot under a ring shows through it, and its reports are in the ring's
    # pop-up, under the place's own name.
    assert seen["seen_through"] == [0, 0]
    here, elsewhere = seen["boxes"]
    assert here[1:3] == ["Place 1", "1 report, 1 with aurora"]
    assert here[-1] == "See it"
    assert elsewhere == ["Home"]
    assert seen["can_be_named"] == [False, True, False, False]
    assert seen["added"] == {
        "place": "Report",
        "spot": {"lat": 45.97, "lon": -92.1},
        "nickname": "Boat landing",
        "active": False,
    }
    assert (seen["named"], seen["dot"]) == (0, "Boat landing")
    assert seen["renamed"] == ["Cabin"] * 3
    assert seen["refused"] == "Cabin"
    # "Alert at" starts at 1, its slider and its box; only the host's goes to 0.
    assert seen["lowest"] == ["1", "1", "0", "0", "0", "0"] * 2
    assert seen["lowest_for_the_host"] == ["0"] * 12


def test_the_page_stops_the_emails_only_when_the_button_is_pressed():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const calls = [], kept = [];
globalThis.history = { replaceState(a, b, path) { location.hash = ""; calls.push("bar " + path); } };
globalThis.localStorage = { getItem: () => null, setItem: (k, v) => kept.push(v), removeItem() {} };
let status = 429;
globalThis.fetch = async (path, opts) => {
  calls.push(opts.method + " " + path);
  return { status, ok: status < 300, headers: { get: () => null },
    json: async () => { if (status === 204) throw new Error("no body"); return { detail: "Too many." }; } };
};
const look = () => ({ calls: calls.splice(0), card: !$("confirm").hidden, signin: !$("signin").hidden,
  button: $("confirm-yes").textContent, message: $("message").textContent });
(async () => {
  const out = {};
  location.hash = "#stop=tok";
  new Function(ACCOUNT_JS)();
  await tick();
  out.opened = look();
  $("confirm-yes").fire("click");
  await tick();
  out.busy = look();
  status = 204;
  $("confirm-yes").fire("click");
  await tick();
  out.done = look();
  out.kept = kept;
  console.log(JSON.stringify(out));
})();
"""
    )
    card = {"card": True, "signin": False, "button": "Stop these emails"}
    post = "POST /api/member/unsubscribe/tok"
    assert seen["opened"] == card | {"calls": [], "message": ""}
    # Refused for now: the button stays for another try.
    assert seen["busy"] == card | {"calls": [post], "message": "Too many."}
    done = seen["done"]
    assert done["calls"] == [post, "bar /account"]
    assert (done["card"], done["signin"]) == (False, True)
    assert "Alerts to that address are off." in done["message"]
    assert "sign in" in done["message"]
    assert seen["kept"] == []  # it signs nobody in


# ── A photo of the night ──────────────────────────────────────────────────────


def jpeg(color="navy") -> bytes:
    """A small JPEG as a phone writes it: lying on its side, with the camera's name in it."""
    exif = Image.Exif()
    exif[0x010F] = "SecretPhone"  # Make
    exif[0x0112] = 6  # Orientation: turn it a quarter to see it upright
    out = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(
        out, "JPEG", exif=exif, comment=b"SecretComment", dpi=(300, 300)
    )
    return out.getvalue()


JPEG = jpeg()


def photo_path(obs: Observation) -> str:
    return f"/api/member/observations/{obs.id}/photo"


def test_a_photo_is_kept_served_replaced_and_removed_for_its_member_only(
    api, on, people, memory_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path))
    who, place = people[ME]
    mine = Observation(
        observed_at=NIGHT,
        saw_aurora=True,
        recipient=ME,
        subscription_id=place.id,
        alert_log_id=sky(memory_db, place, NIGHT).id,
    )
    memory_db.add(mine)
    memory_db.commit()
    path, me, them = photo_path(mine), bearer(who), bearer(people[OTHER][0])

    def listed():
        return [
            (o["id"], o["photo"], o["public"])
            for o in api.get("/api/member/observations", headers=me).json()
        ]

    def names():
        return sorted(f.name for f in tmp_path.iterdir())

    assert listed() == [(mine.id, False, False)]
    assert api.get(path, headers=me).status_code == 404

    assert b"SecretPhone" in JPEG and b"SecretComment" in JPEG
    assert api.put(path, headers=me, content=JPEG).status_code == 204
    assert listed() == [(mine.id, True, False)]
    # Two files, the photo and a small one, under a name that is not the
    # row's id: a deleted row's id goes to someone else's report.
    kept = names()
    assert len(kept) == 2 and kept[1] == kept[0][:32] + "_s.jpg"
    assert str(mine.id) != kept[0][:32]
    r = api.get(path, headers=me)
    assert r.status_code == 200 and r.content == (tmp_path / kept[0]).read_bytes()
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    # Drawn again: upright, and with nothing the camera wrote into the file.
    for name in kept:
        stored = (tmp_path / name).read_bytes()
        assert b"Secret" not in stored and b"Exif" not in stored
        with Image.open(io.BytesIO(stored)) as picture:
            assert picture.size == (48, 64) and not picture.getexif()
            # What a JPEG always says about itself, and nothing a camera adds.
            assert not set(picture.info) - {
                "jfif",
                "jfif_version",
                "jfif_unit",
                "jfif_density",
            }

    # To another member the report does not exist, whatever they try.
    for method in ("GET", "PUT", "DELETE"):
        r = api.request(method, path, headers=them, content=jpeg("red"))
        assert (r.status_code, r.json()) == (404, {"detail": "No such report."})
    assert names() == kept

    # A second photo replaces the first, files and all.
    assert api.put(path, headers=me, content=jpeg("green")).status_code == 204
    kept_now = names()
    assert len(kept_now) == 2 and not set(kept_now) & set(kept)

    # Not a JPEG, or a byte over the limit: refused, and the photo there stays.
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    for junk in (b"<html>", b"\xff\xd8\xff\xe0 not a picture", png.getvalue()):
        assert api.put(path, headers=me, content=junk).status_code == 422
    monkeypatch.setattr(member, "_PHOTO_BYTES", len(JPEG))
    assert api.put(path, headers=me, content=JPEG + b"!").status_code == 413
    assert names() == kept_now
    assert api.put(path, headers=me, content=JPEG).status_code == 204
    kept_now = names()

    # A folder that cannot be written (a full disk too): 503, nothing left over.
    tmp_path.chmod(0o500)
    assert api.put(path, headers=me, content=JPEG).status_code == 503
    tmp_path.chmod(0o700)
    assert names() == kept_now

    # The file went missing: no photo to show, and a new one can be sent.
    (tmp_path / kept_now[0]).unlink()
    assert api.get(path, headers=me).status_code == 404
    assert api.put(path, headers=me, content=JPEG).status_code == 204

    assert api.delete(path, headers=me).status_code == 204
    assert names() == [] and listed() == [(mine.id, False, False)]
    assert api.get(path, headers=me).status_code == 404


def test_a_large_picture_is_unpacked_small_and_kept_at_the_long_side(monkeypatch):
    monkeypatch.setattr(photos, "_SIDE", 8)
    monkeypatch.setattr(photos, "_SMALL_SIDE", 4)
    for size, kept in (((64, 48), (8, 6)), ((64, 1), (8, 1)), ((3, 200), (1, 8))):
        out = io.BytesIO()
        Image.new("RGB", size, "navy").save(out, "JPEG")
        big, small = photos.clean(out.getvalue())
        with Image.open(io.BytesIO(big)) as picture:
            assert picture.size == kept
        with Image.open(io.BytesIO(small)) as picture:
            assert max(picture.size) == 4


def test_a_picture_too_large_to_unpack_is_refused(monkeypatch):
    monkeypatch.setattr(photos, "_MAX_PIXELS", 64 * 48 - 1)
    with pytest.raises(ValueError, match="too many pixels"):
        photos.clean(JPEG)


def test_a_report_answers_where_its_photo_goes(
    api, on, night, places, people, memory_db, monkeypatch, tmp_path
):
    who, home = people[ME]
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path))
    assert api.get("/api/member/me", headers=bearer(who)).json()["photos"] is True
    # Newer reports are there: the header names this one, old as its night is.
    for i in range(3):
        assert elsewhere(api, who, f"41.{i},-112.0").status_code == 201
    old = dt.datetime(2024, 10, 11, 4)
    r = elsewhere(api, who, when=old)
    where = r.headers["location"]
    assert where == f"/api/member/observations/{my_reports(api, who)[-1]['id']}"

    # A picture the server cannot read is refused, and the report stays.
    r = api.put(where + "/photo", headers=bearer(who), content=b"not a picture")
    assert r.status_code == 422 and "JPEG" in r.json()["detail"]
    mine = memory_db.query(Observation).filter(Observation.observed_at == old).one()
    assert mine.photo is None

    r = api.put(where + "/photo", headers=bearer(who), content=JPEG)
    assert r.status_code == 204
    memory_db.refresh(mine)
    assert mine.photo and mine.photo_public_at is None

    # At a place of mine and at an alert's site too, and for a corrected report.
    snapshot = sky(memory_db, home, NIGHT)
    alert = drive_alert(memory_db, home, NIGHT - HOUR)
    first = report(api, who, home.id).headers["location"]
    assert report(api, who, home.id, saw_aurora=False).headers["location"] == first
    site = report(api, who, None, alert_id=alert.id).headers["location"]
    for path, row in ((first, snapshot), (site, alert)):
        obs = memory_db.query(Observation).filter_by(alert_log_id=row.id).one()
        assert path + "/photo" == photo_path(obs)


# ── Showing a photo to everyone ───────────────────────────────────────────────


def test_a_barred_address_loses_its_account_until_it_is_allowed(
    api, on, smtp, people, memory_db, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path))
    monkeypatch.setattr(photos, "SessionLocal", lambda: memory_db)
    monkeypatch.setattr(memory_db, "close", lambda: None)
    migrated = []
    monkeypatch.setattr(photos, "init_db", lambda: migrated.append(1))
    (who, place), (other, other_place) = people[ME], people[OTHER]
    old_link = bearer(who)
    # An email change is waiting, and an earlier one can still be undone:
    # neither link may become a way back in.
    who.pending_address, who.pending_token = "new@example.com", "waiting"
    who.undo_address, who.undo_token = "old@example.com", "way-back"
    who.pending_expires_at = who.undo_expires_at = utcnow() + HOUR
    # And a sign-in code is waiting, which must not outlast the bar.
    who.signin_code, who.signin_expires_at, who.signin_tries = (
        "ABCDEF",
        utcnow() + HOUR,
        0,
    )
    memory_db.commit()
    assert api.get("/api/member/me", headers=old_link).status_code == 200

    with pytest.raises(SystemExit):
        photos.main(["bar", "stranger@example.com"])
    photos.main(["bar", ME])
    for row in (who, place, other, other_place):
        memory_db.refresh(row)
    assert who.barred_at is not None and other.barred_at is None
    # No alerts, at this address only.
    assert place.active is False and other_place.active is True
    # No way in: their browsers are signed out, the waiting change is gone, and
    # no sign-in code is mailed.  The answer is what a stranger gets.
    assert api.get("/api/member/me", headers=old_link).status_code == 401
    assert confirm(api, "waiting").status_code == 404
    assert undo(api, "way-back").status_code == 404
    # Not even with a token that some route handed out after the bar.
    late = bearer(who)
    assert api.get("/api/member/me", headers=late).status_code == 401
    # A closed account answers like an address that gets no alerts.
    asked = ask(api, ME)
    assert (asked.status_code, asked.json()) == (404, {"detail": member.NO_ALERTS})
    assert sent() == []
    # Nobody else is touched.
    assert api.get("/api/member/me", headers=bearer(other)).status_code == 200
    assert ask(api, OTHER).status_code == 202 and len(sent()) == 1

    # The host can see who is barred, and "allow" is for those only.
    capsys.readouterr()
    photos.main(["list"])
    assert f"barred: {ME} " in capsys.readouterr().out
    with pytest.raises(SystemExit):
        photos.main(["allow", OTHER])
    capsys.readouterr()
    photos.main(["allow", ME])
    assert "no longer public" not in capsys.readouterr().out
    # The command brought the database up to date each time it ran.
    assert len(migrated) == 5
    memory_db.refresh(who)
    assert who.barred_at is None
    # The browsers from before stay signed out.
    assert api.get("/api/member/me", headers=old_link).status_code == 401
    assert sign_in(api, ME, "ABC-DEF").status_code == 403
    # A code is mailed again; the alerts stay off until the member turns them on.
    assert ask(api, ME).status_code == 202 and len(sent()) == 2
    r = api.get("/api/member/me", headers=bearer(who))
    assert r.status_code == 200
    assert [s["active"] for s in r.json()["subscriptions"]] == [False]


def test_a_place_is_blurred_to_a_square_of_about_50_km():
    for lat, lon in ((41.7, -111.8), (64.84, -147.72), (-45.03, 168.66), (0.1, 0.1)):
        near = photos.blur(lat, lon)
        assert near == photos.blur(*near)  # the centre of its own square
        # Never more than half the diagonal away, and not the place itself.
        assert 0 < lattice.haversine_km(lat, lon, *near) <= 36
    # Two houses a kilometre apart are the same place to everyone else.
    assert photos.blur(41.70, -111.80) == photos.blur(41.71, -111.81)
    assert photos.blur(41.7, -111.8) != photos.blur(42.3, -111.8)
    # The squares are 50 km wide, in Utah and in Alaska: 20 km east or north of
    # a square's centre is still that square, and 30 km is the next one.
    for lat, lon in ((41.7, -111.8), (64.84, -147.72)):
        mid_lat, mid_lon = photos.blur(lat, lon)
        per_deg_lon = 111.195 * math.cos(math.radians(mid_lat))
        assert photos.blur(mid_lat + 20 / 111.195, mid_lon) == (mid_lat, mid_lon)
        assert photos.blur(mid_lat, mid_lon + 20 / per_deg_lon) == (mid_lat, mid_lon)
        assert photos.blur(mid_lat + 30 / 111.195, mid_lon) != (mid_lat, mid_lon)
        assert photos.blur(mid_lat, mid_lon + 30 / per_deg_lon) != (mid_lat, mid_lon)
    # Beside the line where east meets west: still a longitude, still near.
    for lon in (179.99, -179.99):
        near = photos.blur(64.84, lon)
        assert -180 <= near[1] < 180
        assert lattice.haversine_km(64.84, lon, *near) <= 36


def test_a_shared_photo_is_public_with_a_blurred_place_until_it_is_not(
    api, on, people, memory_db, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path))
    # The host's command and the daily run open a session and close it.
    monkeypatch.setattr(photos, "SessionLocal", lambda: memory_db)
    monkeypatch.setattr(memory_db, "close", lambda: None)
    monkeypatch.setattr(photos, "init_db", lambda: None)
    who, place = people[ME]
    logged = sky(memory_db, place, NIGHT)
    logged.kp_index = 5.3
    old = Observation(
        observed_at=NIGHT,
        saw_aurora=True,
        intensity=3,
        note="from my porch",
        recipient=ME,
        subscription_id=place.id,
        alert_log_id=logged.id,
    )
    # Tonight, away from my places, and not shared at first.
    recent = Observation(
        observed_at=utcnow() - HOUR,
        saw_aurora=False,
        recipient=ME,
        lat=41.93,
        lon=-112.71,
        place="Snowville, my uncle's field",
    )
    memory_db.add_all([old, recent])
    memory_db.commit()
    me, them = bearer(who), bearer(people[OTHER][0])
    share, share_recent = photo_path(old) + "/public", photo_path(recent) + "/public"
    for obs in (old, recent):
        assert api.put(photo_path(obs), headers=me, content=JPEG).status_code == 204
    old_name, recent_name = old.photo, recent.photo

    def public(days=0):
        r = api.get(f"/api/public/photos?days={days}")
        assert r.status_code == 200
        return r

    def file(name, small=False):
        return api.get(f"/api/public/photos/{name}{'_s' if small else ''}.jpg")

    # Nothing is public until its member says so, and agrees to the rules.
    assert public().json() == [] and file(old_name).status_code == 404
    assert api.put(share, headers=me, json={"agree": False}).status_code == 422
    assert api.put(share, headers=them, json={"agree": True}).status_code == 404
    assert public().json() == [] and who.photo_terms_at is None

    assert api.put(share, headers=me, json={"agree": True}).status_code == 204
    memory_db.refresh(who)
    assert who.photo_terms_at is not None
    r = public()
    assert r.json() == [
        {
            "name": old_name,
            "observed_at": "2026-01-15T07:00:00Z",
            # Logan is at 41.7, -111.8.
            "lat": photos.blur(41.7, -111.8)[0],
            "lon": photos.blur(41.7, -111.8)[1],
            "timezone": "America/Denver",
            "saw_aurora": True,
            "intensity": 3,
            "kp": 5.3,
        }
    ]
    # Not who, not where exactly, not what they wrote.
    for private in (ME, "Logan", "porch", "41.7,", "-111.8"):
        assert private not in r.text
    assert "max-age=60" in r.headers["cache-control"]
    # The pictures: the shared one's two files, and no other file in the folder.
    big, small = file(old_name), file(old_name, small=True)
    assert big.status_code == small.status_code == 200
    assert big.headers["content-type"] == "image/jpeg"
    # Kept by a browser for minutes, not days: a photo can be taken back.
    assert big.headers["cache-control"] == "public, max-age=300"
    assert big.headers["x-content-type-options"] == "nosniff"
    assert len(small.content) < len(big.content) or small.content != big.content
    assert big.content == api.get(photo_path(old), headers=me).content
    assert file(recent_name).status_code == 404
    assert api.get("/api/public/photos/public.json").status_code == 422
    assert api.get("/api/public/photos/..%2Fpublic.json").status_code in (404, 422)

    # The time range: a year-old night is not in the last day, tonight is.
    assert api.put(share_recent, headers=me, json={"agree": True}).status_code == 204
    assert [p["name"] for p in public().json()] == [recent_name, old_name]
    assert [p["name"] for p in public(days=1).json()] == [recent_name]
    assert "Snowville" not in public().text and "uncle" not in public().text
    assert api.delete(share_recent, headers=me).status_code == 204
    assert [p["name"] for p in public().json()] == [old_name]

    # The list cannot be written (a full disk): taking a photo back fails as a
    # whole.  It is still shown, and its member's page says so; never private
    # on the page and public on the map.
    tmp_path.chmod(0o500)
    assert api.delete(share, headers=me).status_code == 503
    tmp_path.chmod(0o700)
    assert [p["name"] for p in public().json()] == [old_name]
    mine = api.get("/api/member/observations", headers=me).json()
    assert [o["public"] for o in mine if o["id"] == old.id] == [True]
    # A list that was cut off shows nothing, and the next start writes it again.
    (tmp_path / "public.json").write_text('[{"name": ')
    assert public().json() == [] and file(old_name).status_code == 404
    photos.refresh()
    assert [p["name"] for p in public().json()] == [old_name]

    # What the report says changed after it was shared: on the list from the
    # next daily run.
    old.intensity = 4
    memory_db.commit()
    assert public().json()[0]["intensity"] == 3
    photos.refresh()
    assert public().json()[0]["intensity"] == 4

    # A new photo on the report is private again, and so is no photo.
    assert (
        api.put(photo_path(old), headers=me, content=jpeg("green")).status_code == 204
    )
    assert public().json() == [] and file(old_name).status_code == 404
    assert api.put(share, headers=me, json={"agree": True}).status_code == 204
    assert len(public().json()) == 1
    assert api.delete(photo_path(old), headers=me).status_code == 204
    assert public().json() == []

    # The host takes one down, and stops an address from sharing.
    assert api.put(photo_path(old), headers=me, content=JPEG).status_code == 204
    assert api.put(share, headers=me, json={"agree": True}).status_code == 204
    memory_db.refresh(old)
    photos.main(["list"])
    assert capsys.readouterr().out.split()[0] == old.photo
    # A name that is no public photo is an error, not "0 photos" and success.
    with pytest.raises(SystemExit):
        photos.main(["remove", "0" * 32])
    capsys.readouterr()
    # The name as copied from the small picture's address.
    photos.main(["remove", old.photo + "_s.jpg"])
    # Down, and still its member's own.
    assert public().json() == []
    assert api.get(photo_path(old), headers=me).status_code == 200
    assert api.put(share, headers=me, json={"agree": True}).status_code == 204
    # Breaking the rules costs the account: every photo down, and no way in.
    photos.main(["bar", ME])
    assert "its account is closed" in capsys.readouterr().out
    assert public().json() == [] and file(old.photo).status_code == 404
    assert api.put(share, headers=me, json={"agree": True}).status_code == 401
    assert public().json() == []
    photos.main(["allow", ME])
    memory_db.refresh(who)
    me = bearer(who)
    # Allowed back, the photo is still theirs, and private.
    assert api.get(photo_path(old), headers=me).status_code == 200
    assert public().json() == []
    assert api.put(share, headers=me, json={"agree": True}).status_code == 204
    assert len(public().json()) == 1

    # A server that keeps no photos shows none.
    monkeypatch.setattr(settings, "photo_dir", "")
    assert api.get("/api/public/photos").status_code == 404
    assert file(old.photo).status_code == 404


@pytest.fixture
def shared(api, on, people, memory_db, monkeypatch, tmp_path):
    """A report of ME's with a photo that everyone sees; PHOTO_DIR is tmp_path."""
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path))
    obs = Observation(
        observed_at=NIGHT, saw_aurora=True, recipient=ME, lat=41.93, lon=-112.71
    )
    memory_db.add(obs)
    memory_db.commit()
    me = bearer(people[ME][0])
    assert api.put(photo_path(obs), headers=me, content=JPEG).status_code == 204
    r = api.put(photo_path(obs) + "/public", headers=me, json={"agree": True})
    assert r.status_code == 204
    return obs


def broken(*args):
    raise OSError(30, "Read-only file system")


def shown(api) -> list[str]:
    """The names on the public list whose pictures are served."""
    names = [p["name"] for p in api.get("/api/public/photos?days=0").json()]
    return [
        n for n in names if api.get(f"/api/public/photos/{n}.jpg").status_code == 200
    ]


def test_a_report_can_be_corrected_by_its_member_only(api, on, people, memory_db):
    who, place = people[ME]
    logged = sky(memory_db, place, NIGHT)
    obs = Observation(
        observed_at=NIGHT,
        saw_aurora=True,
        intensity=2,
        note="a guess",
        recipient=ME,
        subscription_id=place.id,
        alert_log_id=logged.id,
        source="member_page",
    )
    memory_db.add(obs)
    memory_db.commit()
    path = f"/api/member/observations/{obs.id}"
    right = {"saw_aurora": False, "intensity": 1, "clouds": "partly", "note": " "}

    assert api.put(path, json=right).status_code == 401
    r = api.put(path, headers=bearer(people[OTHER][0]), json=right)
    assert r.status_code == 404
    for wrong in ({"intensity": 1}, right | {"intensity": 4}, right | {"clouds": "x"}):
        assert api.put(path, headers=bearer(who), json=wrong).status_code == 422
    memory_db.refresh(obs)
    assert (obs.saw_aurora, obs.intensity, obs.note) == (True, 2, "a guess")

    # Not the time or the place, which chose the sky it is linked to.
    for moved in ({"observed_at": "2026-01-14T07:00:00Z"}, {"location": "Snowville"}):
        r = api.put(path, headers=bearer(who), json=right | moved)
        assert r.status_code == 422 and "somewhere else" in r.json()["detail"]
    memory_db.refresh(obs)
    assert obs.saw_aurora is True
    assert api.put(path, headers=bearer(who), json=right).status_code == 204
    memory_db.refresh(obs)
    assert (obs.saw_aurora, obs.intensity, obs.clouds) == (False, 1, "partly")
    assert obs.note is None
    assert (obs.observed_at, obs.alert_log_id) == (NIGHT, logged.id)
    assert (obs.subscription_id, obs.place) == (place.id, None)
    assert memory_db.query(Observation).count() == 1


def test_a_report_from_somewhere_else_can_be_moved(
    api, on, night, places, people, memory_db
):
    who = people[ME][0]
    assert elsewhere(api, who, intensity=1).status_code == 201
    (listed,) = my_reports(api, who)
    assert listed["elsewhere"] is True
    obs = memory_db.query(Observation).one()
    logged = AlertLog(checked_at=NIGHT, backfilled=True)
    memory_db.add(logged)
    memory_db.flush()
    obs.alert_log_id = logged.id
    memory_db.commit()

    def move(status=204, **body):
        r = api.put(
            f"/api/member/observations/{obs.id}",
            headers=bearer(who),
            json={"saw_aurora": True, "intensity": 1} | body,
        )
        assert r.status_code == status, r.text
        memory_db.refresh(obs)
        return r

    # The same clock hour is the same sky.
    move(observed_at="2026-01-15T00:10")
    assert obs.observed_at == NIGHT + dt.timedelta(minutes=10)
    assert obs.alert_log_id == logged.id
    # Another hour, and another place, wait for theirs.
    move(observed_at="2026-01-14T22:30")
    assert obs.observed_at == NIGHT - dt.timedelta(minutes=90)
    assert (obs.alert_log_id, obs.lat, obs.lon) == (None, *SNOWVILLE)
    obs.alert_log_id = logged.id
    memory_db.commit()
    spot = {"lat": 46.78, "lon": -92.1}
    move(location="Duluth", spot=spot, observed_at="2026-01-14T22:30")
    # Half past ten there, an hour ahead of Utah.
    assert obs.observed_at == NIGHT - dt.timedelta(minutes=150)
    assert (obs.lat, obs.lon, obs.place) == (46.78, -92.1, "Duluth")
    assert obs.alert_log_id is None

    # Held to the rules of a new report, and nothing is changed on a refusal.
    kept = obs.observed_at
    for wrong in ("2026-01-14T12:00", "2027-01-14T22:30", "1939-01-14T22:30"):
        move(422, observed_at=wrong, saw_aurora=False)
    move(422, observed_at="2026-01-14")
    # One label for one place and hour.
    elsewhere(api, who, "46.78,-92.1", NIGHT - 5 * HOUR)
    r = move(409, observed_at=f"{(NIGHT - 5 * HOUR).isoformat()}Z")
    assert "already have a report" in r.json()["detail"]
    assert (obs.observed_at, obs.saw_aurora) == (kept, True)


def test_a_report_moved_while_its_old_sky_is_linked_waits_again(
    sessions, places, monkeypatch
):
    """The daily look-up runs in its own session while the new place is searched for."""
    monkeypatch.setattr(member, "utcnow", lambda: NIGHT + HOUR)
    with sessions() as db:
        obs = Observation(
            observed_at=NIGHT, saw_aurora=True, recipient=ME, lat=46.8, lon=-92.1
        )
        db.add(obs)
        db.commit()
        obs_id = obs.id

    def search(place, spot):
        with sessions() as other:
            logged = AlertLog(checked_at=NIGHT, backfilled=True)
            other.add(logged)
            other.flush()
            other.get(Observation, obs_id).alert_log_id = logged.id
            other.commit()
        return SNOWVILLE

    monkeypatch.setattr(member, "_locate", search)
    with sessions() as db:
        who = db.query(Recipient).one()
        moved = member.EditIn(saw_aurora=True, location="Snowville")
        member.correct_observation(obs_id, moved, who, db)
    with sessions() as db:
        obs = db.query(Observation).one()
        assert (obs.lat, obs.lon, obs.alert_log_id) == (*SNOWVILLE, None)


def test_a_report_can_be_deleted_by_its_member_only(
    api, on, people, memory_db, shared, monkeypatch, tmp_path
):
    path = f"/api/member/observations/{shared.id}"
    me, name = bearer(people[ME][0]), shared.photo
    assert api.delete(path, headers=bearer(people[OTHER][0])).status_code == 404
    # A photo that cannot be deleted keeps its report, still shown.
    with monkeypatch.context() as failing:
        failing.setattr(photos, "remove", broken)
        assert api.delete(path, headers=me).status_code == 503
        failing.setattr(settings, "photo_dir", "")
        assert api.delete(path, headers=me).status_code == 503
    assert shown(api) == [name]

    assert api.delete(path, headers=me).status_code == 204
    assert memory_db.query(Observation).count() == 0
    assert shown(api) == [] and not list(tmp_path.glob("*.jpg"))
    assert api.delete(path, headers=me).status_code == 404


def test_a_corrected_report_corrects_its_shared_photo(
    api, on, people, memory_db, monkeypatch, shared
):
    monkeypatch.setattr(photos, "SessionLocal", lambda: memory_db)
    monkeypatch.setattr(memory_db, "close", lambda: None)
    r = api.put(
        f"/api/member/observations/{shared.id}",
        headers=bearer(people[ME][0]),
        json={"saw_aurora": False, "intensity": 1},
    )
    assert r.status_code == 204
    (listed,) = api.get("/api/public/photos?days=0").json()
    assert (listed["saw_aurora"], listed["intensity"]) == (False, 1)
    assert shown(api) == [shared.photo]


@pytest.mark.parametrize("fails", ["write_public", "remove"])
def test_a_photo_that_could_not_be_removed_can_be_removed_again(
    api, people, shared, monkeypatch, tmp_path, fails
):
    path, me, name = photo_path(shared), bearer(people[ME][0]), shared.photo
    with monkeypatch.context() as failing:
        failing.setattr(photos, fails, broken)
        assert api.delete(path, headers=me).status_code == 503
    # Nothing changed: still its member's and still public, on the page and on
    # the map.
    assert api.get(path, headers=me).status_code == 200
    mine = api.get("/api/member/observations", headers=me).json()
    assert [o["public"] for o in mine] == [True] and shown(api) == [name]

    assert api.delete(path, headers=me).status_code == 204
    assert shown(api) == []
    assert [f.name for f in tmp_path.iterdir()] == ["public.json"]


def test_a_reply_that_disagrees_corrects_its_shared_photo(
    api, on, people, memory_db, monkeypatch, shared
):
    """Not at the next start or the daily job: the gallery says what the report says."""
    monkeypatch.setattr(photos, "SessionLocal", lambda: memory_db)
    monkeypatch.setattr(memory_db, "close", lambda: None)
    alert = sky(memory_db, people[ME][1], NIGHT)
    alert.alerted, shared.alert_log_id = True, alert.id
    memory_db.commit()
    observations.record_observation(
        memory_db,
        saw_aurora=False,
        observed_at=NIGHT + HOUR,
        recipient=ME,
        source="email_reply",
        link="reply",
    )
    (listed,) = api.get("/api/public/photos?days=0").json()
    assert listed["saw_aurora"] is False and shown(api) == [shared.photo]


def test_a_share_that_was_refused_does_not_go_public_later(
    api, people, shared, memory_db, monkeypatch
):
    monkeypatch.setattr(photos, "SessionLocal", lambda: memory_db)
    monkeypatch.setattr(memory_db, "close", lambda: None)
    share, me, name = (
        photo_path(shared) + "/public",
        bearer(people[ME][0]),
        shared.photo,
    )

    def share_on_a_full_disk() -> bool:
        """Whether the member's page then says that the photo is public."""
        with monkeypatch.context() as failing:
            failing.setattr(photos, "write_public", broken)
            assert api.put(share, headers=me, json={"agree": True}).status_code == 503
        return api.get("/api/member/observations", headers=me).json()[0]["public"]

    # Shared already: the list still has it, and the page must not say otherwise.
    assert share_on_a_full_disk() is True and shown(api) == [name]

    assert api.delete(share, headers=me).status_code == 204
    assert share_on_a_full_disk() is False
    photos.refresh()  # the next start, or the daily job
    assert shown(api) == []


def test_a_replaced_photo_is_not_public_when_its_files_stay(
    api, people, shared, monkeypatch
):
    path, me, old = photo_path(shared), bearer(people[ME][0]), shared.photo
    with monkeypatch.context() as failing:
        failing.setattr(photos, "remove", broken)
        r = api.put(path, headers=me, content=jpeg("green"))
    assert r.status_code == 204 and shared.photo != old
    assert shown(api) == []
    assert api.get(f"/api/public/photos/{old}.jpg").status_code == 404


def test_a_shared_photo_is_not_replaced_when_the_list_cannot_be_written(
    api, people, shared, monkeypatch, tmp_path
):
    path, me, old = photo_path(shared), bearer(people[ME][0]), shared.photo
    before = sorted(tmp_path.iterdir())
    with monkeypatch.context() as failing:
        failing.setattr(photos, "write_public", broken)
        r = api.put(path, headers=me, content=jpeg("green"))
    assert r.status_code == 503
    # As it was: the old photo, still public, and nothing left of the new one.
    assert shared.photo == old and shown(api) == [old]
    assert sorted(tmp_path.iterdir()) == before


@pytest.mark.parametrize("fails", [["remove"], ["write_public", "remove"]])
def test_a_photo_file_that_stays_behind_is_named_in_the_log(
    api, people, shared, monkeypatch, tmp_path, caplog, fails
):
    path, me = photo_path(shared), bearer(people[ME][0])
    with monkeypatch.context() as failing:
        for name in fails:
            failing.setattr(photos, name, broken)
        api.put(path, headers=me, content=jpeg("green"))
    (left,) = {f.name[:32] for f in tmp_path.glob("*.jpg")} - {shared.photo}
    assert left in caplog.text


def test_a_shared_photo_stays_on_the_map_when_its_replacement_is_not_saved(
    api, people, shared, memory_db, monkeypatch, tmp_path
):
    path, me, old = photo_path(shared), bearer(people[ME][0]), shared.photo
    before = sorted(tmp_path.iterdir())

    def locked():
        raise RuntimeError("database is locked")

    with monkeypatch.context() as failing:
        failing.setattr(memory_db, "commit", locked)
        with pytest.raises(RuntimeError, match="locked"):
            api.put(path, headers=me, content=jpeg("green"))
    # The list was written without it before the commit failed.
    assert shared.photo == old and shown(api) == [old]
    assert sorted(tmp_path.iterdir()) == before


def test_photos_are_off_without_a_folder_and_limited_per_member(
    api, on, people, memory_db, monkeypatch, tmp_path
):
    who = people[ME][0]
    rows = [
        Observation(
            observed_at=NIGHT - i * HOUR,
            saw_aurora=True,
            recipient=ME,
            lat=41.93,
            lon=-112.71,
        )
        for i in range(2)
    ]
    memory_db.add_all(rows)
    memory_db.commit()
    first, second = (photo_path(row) for row in rows)
    me = bearer(who)

    # No PHOTO_DIR: the list says so and the routes answer 404.
    assert settings.photo_dir == ""
    listed = api.get("/api/member/observations", headers=me).json()
    assert [o["photo"] for o in listed] == [None, None]
    for method in ("GET", "PUT", "DELETE"):
        assert api.request(method, first, headers=me, content=JPEG).status_code == 404

    # The folder is away (a drive that is not mounted): nothing is created.
    folder = tmp_path / "photos"
    monkeypatch.setattr(settings, "photo_dir", str(folder))
    for method in ("GET", "PUT", "DELETE"):
        assert api.request(method, first, headers=me, content=JPEG).status_code == 503
    assert not folder.exists()

    # One member's photos are limited; replacing one does not count as
    # another, and neither does someone else's.
    folder.mkdir()
    memory_db.add(
        Observation(
            observed_at=NIGHT,
            saw_aurora=True,
            recipient=OTHER,
            lat=45.7,
            lon=-111.0,
            photo="theirs.jpg",
        )
    )
    memory_db.commit()
    monkeypatch.setattr(member, "_PHOTOS_PER_MEMBER", 1)
    assert api.put(first, headers=me, content=JPEG).status_code == 204
    r = api.put(second, headers=me, content=JPEG)
    assert r.status_code == 422 and "Remove one first" in r.json()["detail"]
    assert api.put(first, headers=me, content=JPEG).status_code == 204
    # One photo: its file and its small picture.
    assert len(list(folder.iterdir())) == 2


def test_a_photo_body_is_read_only_for_a_member_and_only_so_far(
    api, on, people, monkeypatch
):
    # Without a member's token nothing of the body is read.
    def never(self):
        raise AssertionError("the body was read")

    monkeypatch.setattr("starlette.requests.Request.stream", never)
    path = "/api/member/observations/1/photo"
    assert api.put(path, content=JPEG).status_code == 401
    wrong = {"Authorization": "Bearer nobody"}
    assert api.put(path, headers=wrong, content=JPEG).status_code == 401

    def read(stream):
        returned = []
        db = SimpleNamespace(rollback=lambda: returned.append(True))
        request = SimpleNamespace(stream=stream)
        try:
            return asyncio.run(member._photo_body(request, people[ME][0], db))
        finally:
            # The connection the token check took goes back before the wait.
            assert returned == [True]

    async def endless():
        while True:
            yield b"x" * 1000

    async def stalled():
        yield b"x"
        await asyncio.sleep(30)

    async def short():
        yield b"ab"
        yield b"c"

    monkeypatch.setattr(member, "_PHOTO_BYTES", 2500)
    monkeypatch.setattr(member, "_PHOTO_SECONDS", 0.05)
    assert read(short) == b"abc"
    with pytest.raises(HTTPException) as too_large:
        read(endless)
    with pytest.raises(HTTPException) as too_slow:
        read(stalled)
    assert (too_large.value.status_code, too_slow.value.status_code) == (413, 408)


# ── Legacy POST /subscribe ────────────────────────────────────────────────────


def test_subscribe_gets_or_creates_the_recipient(api, on, memory_db, admin_auth):
    body = {"channel": "email", "recipient": ME, "locations": ["41.7,-111.8"]}
    first = api.post("/subscribe", json=body, auth=admin_auth)
    second = api.post(
        "/subscribe", json=body | {"locations": ["45.7,-111.0"]}, auth=admin_auth
    )
    assert first.status_code == second.status_code == 201
    api.post(
        "/subscribe",
        json={"phone": PHONE, "locations": ["41.7,-111.8"]},
        auth=admin_auth,
    )

    assert [(r.channel, r.address) for r in memory_db.query(Recipient)] == [
        ("email", ME),
        ("sms", PHONE),
    ]
    who = memory_db.query(Recipient).filter_by(address=ME).one()
    places = api.get("/api/member/me", headers=bearer(who)).json()["subscriptions"]
    assert [p["address"] for p in places] == ["41.7,-111.8", "45.7,-111.0"]
    # The private API does not hand the token out.
    assert who.manage_token not in first.text + second.text


def test_subscribe_cannot_take_the_address_an_undo_goes_back_to(
    api, on, smtp, people, memory_db, monkeypatch, admin_auth
):
    looked_up = []

    def geocode(address):
        looked_up.append(address)
        return 41.7, -111.8

    monkeypatch.setattr(json_api, "geocode", geocode)
    who = people[ME][0]
    token = moved(api, who)
    body = {"channel": "email", "recipient": ME.upper(), "locations": ["Logan, UT"]}
    r = api.post("/subscribe", json=body, auth=admin_auth)
    assert r.status_code == 409 and "undo" in r.json()["detail"]
    assert memory_db.query(Recipient).filter_by(address=ME).count() == 0
    assert looked_up == []
    # Any other address is added as before.
    other = body | {"recipient": "third@example.com"}
    assert api.post("/subscribe", json=other, auth=admin_auth).status_code == 201

    assert undo(api, token).status_code == 200
    assert who.address == ME


@pytest.mark.usefixtures("as_host")
def test_subscribe_writes_nothing_when_a_place_is_not_found(
    api, memory_db, monkeypatch
):
    def geocode(address):
        # Nothing may be pending (holding SQLite's write lock) during the lookup.
        assert not memory_db.new and memory_db.query(Recipient).count() == 0
        raise ValueError("Could not geocode address: 'Nowhere'")

    monkeypatch.setattr(json_api, "geocode", geocode)
    body = {"channel": "email", "recipient": ME, "locations": ["Nowhere"]}
    assert api.post("/subscribe", json=body).status_code == 422
    assert memory_db.query(Recipient).count() == 0


# ── The admin page through the admin's own sign-in (ADMIN_EMAIL) ──────────────

ADMIN_PW = "correct horse battery"


def member_token(who: Recipient) -> dict[str, str]:
    return {"X-Member-Token": signed(who)}


@pytest.fixture
def admin_is_me(monkeypatch, on):
    monkeypatch.setattr(settings, "admin_email", ME)
    admin._invite_budget._calls.clear()


@pytest.mark.parametrize(
    "value",
    [" Me@Example.com ", "me", "me@example", "a@b@c.com", "@", "Me <me@example.com>"],
)
def test_admin_email_is_an_address_a_member_can_have(value):
    """ADMIN_EMAIL takes what normalize_address takes, so it can match a member."""
    try:
        want = email_channel.normalize_address(value)
    except ValueError:
        with pytest.raises(ValueError, match="ADMIN_EMAIL"):
            Settings(_env_file=None, admin_email=value)
    else:
        assert Settings(_env_file=None, admin_email=value).admin_email == want


def test_admin_email_needs_the_member_page(api, people, monkeypatch):
    monkeypatch.setattr(settings, "admin_email", ME)
    assert settings.public_base_url == ""
    for path in ("/admin", "/api/admin/overview"):
        assert api.get(path, headers=member_token(people[ME][0])).status_code == 404


def test_the_admins_sign_in_opens_the_admin_page(api, admin_is_me, people):
    who = people[ME][0]
    page = api.get("/admin")
    assert page.status_code == 200 and "/static/admin.js" in page.text
    assert ME not in page.text and "Logan" not in page.text
    r = api.get("/api/admin/overview", headers=member_token(who))
    assert r.status_code == 200 and r.json()["counts"]["subscriptions_active"] == 3
    assert api.get("/api/member/me", headers=bearer(who)).json()["is_admin"] is True


@pytest.mark.parametrize("who", [OTHER, PHONE])
def test_another_members_sign_in_does_not(api, admin_is_me, people, who):
    r = api.get("/api/admin/overview", headers=member_token(people[who][0]))
    assert r.status_code == 401 and "Logan" not in r.text
    # No password is set, so the browser must not be told to ask for one.
    assert "www-authenticate" not in r.headers


@pytest.mark.parametrize(
    "headers", [{}, {"X-Member-Token": ""}, {"X-Member-Token": "x"}]
)
def test_no_sign_in_does_not(api, admin_is_me, people, headers):
    assert api.get("/api/admin/overview", headers=headers).status_code == 401


def test_only_the_admin_is_told_so(api, admin_is_me, people):
    other = people[OTHER][0]
    assert api.get("/api/member/me", headers=bearer(other)).json()["is_admin"] is False


def test_a_phone_with_the_admins_address_is_not_the_admin(api, admin_is_me, memory_db):
    # Only an email member proved they read that mailbox.
    who = recipient_for(memory_db, "sms", ME)
    memory_db.commit()
    assert api.get("/api/admin/overview", headers=member_token(who)).status_code == 401


def test_the_password_still_opens_it_and_the_json_api_takes_only_the_password(
    api, admin_is_me, people, monkeypatch
):
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    who = people[ME][0]
    assert api.get("/api/admin/overview", auth=("admin", ADMIN_PW)).status_code == 200
    assert api.get("/api/admin/overview", headers=member_token(who)).status_code == 200
    # Without either, the browser is asked for the password.
    r = api.get("/api/admin/overview")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    # The private JSON API changes things: the admin's sign-in does not open it.
    for headers in (member_token(who), bearer(who)):
        assert api.get(f"/subscriptions/{PHONE}", headers=headers).status_code == 401
    assert (
        api.get(f"/subscriptions/{PHONE}", auth=("admin", ADMIN_PW)).status_code == 200
    )


def test_the_pages_link_to_admin_and_send_the_sign_in_in_its_own_header(api):
    assert (
        'id="admin-link" href="/admin" hidden' in api.get("/static/account.html").text
    )
    assert "me.is_admin" in api.get("/static/account.js").text
    assert 'headers["X-Member-Token"] = token' in api.get("/static/admin.js").text


def test_with_a_password_only_a_members_sign_in_is_ignored(
    api, on, people, monkeypatch
):
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    assert settings.admin_email == ""
    who = people[ME][0]
    for path in ("/admin", "/api/admin/overview"):
        r = api.get(path, headers=member_token(who))
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Basic")
    assert api.get("/api/member/me", headers=bearer(who)).json()["is_admin"] is False


def test_with_both_the_page_is_open_and_the_data_is_not(
    api, admin_is_me, people, monkeypatch
):
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    assert api.get("/admin").status_code == 200
    r = api.get("/api/admin/overview", headers=member_token(people[OTHER][0]))
    assert r.status_code == 401 and "Logan" not in r.text


def test_admin_email_without_the_member_page_leaves_only_the_password(
    api, people, monkeypatch
):
    monkeypatch.setattr(settings, "admin_email", ME)
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    who = people[ME][0]
    assert api.get("/admin").status_code == 401
    assert api.get("/api/admin/overview", headers=member_token(who)).status_code == 401
    assert api.get("/api/admin/overview", auth=("admin", ADMIN_PW)).status_code == 200


def test_an_admin_who_changes_their_address_is_no_longer_the_admin(
    api, admin_is_me, people, memory_db
):
    who = people[ME][0]
    old = member_token(who)
    member._move(memory_db, who, "new@example.com", {})
    memory_db.commit()
    memory_db.refresh(who)
    for headers in (old, member_token(who)):
        assert api.get("/api/admin/overview", headers=headers).status_code == 401
    assert api.get("/api/member/me", headers=bearer(who)).json()["is_admin"] is False


@pytest.mark.parametrize("path", ["/health", "/docs", "/openapi.json"])
def test_the_admins_sign_in_opens_nothing_else(
    api, admin_is_me, people, monkeypatch, path
):
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    who = people[ME][0]
    for headers in (member_token(who), bearer(who)):
        r = api.get(path, headers=headers)
        assert r.status_code == 401 or r.json() == {"status": "ok"}


# ── "Add a person" on the admin page ──────────────────────────────────────────

NEW = "new@example.com"


def add(api, who, email=NEW, **kw):
    headers = member_token(who) if who else {}
    return api.post("/api/admin/people", json={"email": email}, headers=headers, **kw)


def test_the_admin_invites_a_person(api, admin_is_me, smtp, people, memory_db):
    r = add(api, people[ME][0], email=f"  {NEW.upper()} ")
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"recipient_masked": "n...@example.com"}
    who = memory_db.query(Recipient).filter_by(channel="email", address=NEW).one()
    # A member with no place: no alerts until they add one.
    assert memory_db.query(Subscription).filter_by(recipient_id=who.id).count() == 0
    (mail,) = sent()
    assert (mail["To"], mail["Subject"]) == (NEW, messages.INVITE_SUBJECT)
    body = mail.get_content()
    # Who added them and where to go, and nothing that signs anyone in.
    assert f"{BASE}/account" in body and ME in body
    assert who.manage_token not in body and "#" not in body
    # They sign in like any member, and their page is empty.
    assert ask(api, NEW).status_code == 202 and len(sent()) == 2
    assert api.get("/api/member/me", headers=bearer(who)).json()["subscriptions"] == []


def test_an_invited_address_without_a_place_is_mailed_again(
    api, admin_is_me, smtp, people, memory_db
):
    me = people[ME][0]
    assert add(api, me).status_code == 201 and add(api, me).status_code == 201
    assert [m["To"] for m in sent()] == [NEW, NEW]
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 1


def test_an_address_that_has_places_is_not_invited(
    api, admin_is_me, smtp, people, memory_db
):
    me, place = people[ME][0], people[OTHER][1]
    r = add(api, me, email=OTHER)
    assert r.status_code == 409 and "already has places" in r.json()["detail"]
    assert sent() == []
    # A place they took off their page does not count: they may have none left.
    place.removed_at, place.active = utcnow(), False
    memory_db.commit()
    assert add(api, me, email=OTHER).status_code == 201
    assert [m["To"] for m in sent()] == [OTHER]
    assert memory_db.query(Recipient).filter_by(address=OTHER).count() == 1


def test_only_the_admins_sign_in_invites_a_person(
    api, admin_is_me, smtp, people, memory_db, monkeypatch
):
    """Not the password: a browser sends that with a request another site starts."""
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    with_password = add(api, None, auth=("admin", ADMIN_PW))
    assert with_password.status_code == 403
    assert "sign-in" in with_password.json()["detail"]
    assert add(api, None).status_code == 401
    assert add(api, people[OTHER][0]).status_code == 401
    # The member's own header is the wrong place for it.
    r = api.post(
        "/api/admin/people", json={"email": NEW}, headers=bearer(people[ME][0])
    )
    assert r.status_code == 401
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 0
    assert sent() == []


def test_a_bad_address_is_not_invited(api, admin_is_me, smtp, people, memory_db):
    me = people[ME][0]
    assert add(api, me, email="not an address").status_code == 422
    assert add(api, me, email=PHONE).status_code == 422
    assert memory_db.query(Recipient).count() == len(people) and sent() == []


def test_nobody_is_invited_from_a_server_without_email(
    api, admin_is_me, people, memory_db
):
    """No SMTP: the invite could not go, and no sign-in code after it."""
    r = add(api, people[ME][0])
    assert r.status_code == 503 and "SMTP" in r.json()["detail"]
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 0


def test_an_invite_that_was_not_sent_can_be_sent_again(
    api, admin_is_me, smtp, people, memory_db
):
    me = people[ME][0]
    FakeSMTP.fail_login = True
    r = add(api, me)
    assert r.status_code == 502 and "Press Invite again" in r.json()["detail"]
    assert sent() == []
    FakeSMTP.fail_login = False
    assert add(api, me).status_code == 201
    assert [m["To"] for m in sent()] == [NEW]
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 1


def test_invites_are_capped(api, admin_is_me, smtp, people, memory_db, monkeypatch):
    """A stolen admin sign-in must not mail a list of strangers."""
    assert (admin._invite_budget.per_minute, admin._invite_budget.per_day) == (10, 100)
    monkeypatch.setattr(admin, "_invite_budget", Budget(per_minute=1, per_day=1))
    me = people[ME][0]
    assert add(api, me).status_code == 201
    r = add(api, me, email="second@example.com")
    assert r.status_code == 429 and "Retry-After" in r.headers
    # Not added either: an address nobody can tell about is not a member.
    assert (
        memory_db.query(Recipient).filter_by(address="second@example.com").count() == 0
    )
    assert [m["To"] for m in sent()] == [NEW]


def test_an_address_whose_member_can_still_undo_a_change_is_not_invited(
    api, admin_is_me, smtp, people, memory_db
):
    """A new recipient there would take the address the undo goes back to."""
    other = people[OTHER][0]
    other.undo_address, other.undo_token = NEW, "way-back"
    other.undo_expires_at = utcnow() + HOUR
    memory_db.commit()
    r = add(api, people[ME][0])
    assert r.status_code == 409 and "undo" in r.json()["detail"]
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 0
    # Once the undo has run out the address is free.
    other.undo_expires_at = utcnow() - HOUR
    memory_db.commit()
    assert add(api, people[ME][0]).status_code == 201


def test_a_closed_admin_account_opens_nothing(
    api, admin_is_me, smtp, people, memory_db
):
    me = people[ME][0]
    me.barred_at = utcnow()
    memory_db.commit()
    assert api.get("/api/admin/overview", headers=member_token(me)).status_code == 401
    assert add(api, me).status_code == 401
    assert memory_db.query(Recipient).filter_by(address=NEW).count() == 0


def test_a_closed_account_is_not_invited(api, admin_is_me, smtp, people, memory_db):
    other = people[OTHER][0]
    other.barred_at = utcnow()
    memory_db.commit()
    r = add(api, people[ME][0], email=OTHER)
    assert r.status_code == 409 and "closed" in r.json()["detail"]
    assert sent() == []


def test_the_admin_page_has_the_form_and_sends_only_the_sign_in(api, admin_is_me):
    page = api.get("/admin").text
    assert '<section class="box" id="add" hidden>' in page and 'id="add-form"' in page
    assert 'id="add-place"' not in page
    script = api.get("/static/admin.js").text
    # Shown only once the overview loaded with a sign-in, and sent in its own header.
    assert '$("add").hidden = !token;' in script and '$("add").hidden = true;' in script
    assert '"X-Member-Token": memberToken() || ""' in script
    assert "innerHTML" not in script


# ── Pairing and testing an inReach on the admin page ──────────────────────────

SPOT = "50.2,-95.4"  # "lat,lon" needs no search


@pytest.fixture
def device(monkeypatch, memory_db):
    """
    A fake Garmin, inReach switched on, and one conversation that waits to be paired.

    The notifier shares the test's session and closes it after a send, so a test
    reads a member's sign-in before the first one.
    """
    garmin = FakeGarmin()
    monkeypatch.setattr(
        inreach,
        "settings",
        Settings(
            _env_file=None,
            inreach_reply_address="aurora@example.com",
            inreach_base_url=GARMIN,
        ),
    )
    notifier = inreach.InReachNotifier(
        transport=garmin.transport(), session_factory=lambda: memory_db
    )
    monkeypatch.setitem(channels._REGISTRY, "inreach", notifier)
    key = notifier.register_recipient(memory_db, TOKEN1)
    row = memory_db.query(InReachConversation).filter_by(conversation_key=key).one()
    admin._test_budget._calls.clear()
    return SimpleNamespace(garmin=garmin, id=row.id, key=key, masked="..." + key[-4:])


def pair(api, headers, device_id, place=SPOT, **kw):
    return api.post(
        f"/api/admin/inreach/{device_id}/subscribe",
        json={"place": place},
        headers=headers,
        **kw,
    )


def send_test(api, headers, device_id, **kw):
    return api.post(
        f"/api/admin/inreach/{device_id}/test",
        headers=headers,
        **kw,
    )


def test_the_admin_pairs_a_waiting_inreach(api, admin_is_me, people, device, memory_db):
    me = member_token(people[ME][0])
    before = api.get("/api/admin/overview", headers=me).json()
    assert [p["id"] for p in before["pairings"]] == [device.id]

    r = pair(api, me, device.id)
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    out = r.json()
    assert (out["channel"], out["recipient"]) == ("inreach", device.masked)
    assert (out["lat"], out["lon"], out["active"]) == (50.2, -95.4, True)
    assert out["conversation_id"] == device.id
    # The conversation is a capability: it is never sent in full.
    assert device.key not in r.text
    sub = memory_db.get(Subscription, out["id"])
    owner = memory_db.query(Recipient).filter_by(channel="inreach").one()
    assert (sub.recipient, sub.recipient_id) == (device.key, owner.id)
    assert (sub.address, sub.threshold) == (SPOT, 30.0)

    after = api.get("/api/admin/overview", headers=me).json()
    assert after["pairings"] == [] and device.key not in json.dumps(after)
    rows = {s["id"]: s["conversation_id"] for s in after["subscriptions"]}
    # Only the inReach row names a conversation, by its row id.
    assert rows.pop(sub.id) == device.id and set(rows.values()) == {None}
    # Pairing sends nothing to the device.
    assert device.garmin.posts == []


def test_an_inreach_is_not_paired_twice_or_without_a_place(
    api, admin_is_me, people, device, memory_db
):
    me = member_token(people[ME][0])
    assert pair(api, me, device.id + 1).status_code == 404
    off_the_globe = pair(api, me, device.id, place="95,200")
    assert off_the_globe.status_code == 422
    # The sentence the member page gives: it says what else can be typed.
    assert "coordinates" in off_the_globe.json()["detail"]
    assert pair(api, me, device.id, place="").status_code == 422
    assert memory_db.query(Subscription).filter_by(channel="inreach").count() == 0

    # The place is stored as typed, without the spaces around it.
    assert pair(api, me, device.id, place=f"  {SPOT} ").status_code == 201
    assert (
        memory_db.query(Subscription).filter_by(channel="inreach").one().address == SPOT
    )
    again = pair(api, me, device.id)
    assert again.status_code == 409 and "already" in again.json()["detail"]
    (sub,) = memory_db.query(Subscription).filter_by(channel="inreach").all()

    # Once its alerts were stopped it can be paired again, unless the account is closed.
    sub.active = False
    owner = memory_db.query(Recipient).filter_by(channel="inreach").one()
    owner.barred_at = utcnow()
    memory_db.commit()
    closed = pair(api, me, device.id)
    assert closed.status_code == 409 and "closed" in closed.json()["detail"]
    owner.barred_at = None
    memory_db.commit()
    assert pair(api, me, device.id).status_code == 201
    assert memory_db.query(Subscription).filter_by(channel="inreach").count() == 2


def test_a_place_search_that_is_down_pairs_nothing_and_says_so(
    api, admin_is_me, people, device, memory_db, monkeypatch
):
    """Nominatim's failures are not ValueError: they must not come out as a bare 500."""
    me, asked = member_token(people[ME][0]), []

    def down(place):
        asked.append(place)
        raise OSError("the place search did not answer")

    monkeypatch.setattr(common, "geocode", down)
    # Only spaces: refused before the search is asked.
    assert pair(api, me, device.id, place="   ").status_code == 422 and asked == []
    r = pair(api, me, device.id, place="Snowville, Utah")
    assert r.status_code == 502 and "Coordinates" in r.json()["detail"]
    assert asked == ["Snowville, Utah"]
    assert memory_db.query(Subscription).filter_by(channel="inreach").count() == 0


@pytest.mark.parametrize("act", [pair, send_test])
def test_only_the_admins_sign_in_pairs_or_tests_an_inreach(
    api, admin_is_me, people, device, memory_db, monkeypatch, act
):
    """Not the password: a browser sends that with a request another site starts."""
    monkeypatch.setattr(settings, "admin_password", ADMIN_PW)
    with_password = act(api, {}, device.id, auth=("admin", ADMIN_PW))
    assert with_password.status_code == 403
    assert "sign-in" in with_password.json()["detail"]
    assert act(api, {}, device.id).status_code == 401
    assert act(api, member_token(people[OTHER][0]), device.id).status_code == 401
    assert memory_db.query(Subscription).filter_by(channel="inreach").count() == 0
    assert device.garmin.posts == []


def test_the_admin_sends_one_test_message(api, admin_is_me, people, device, memory_db):
    me = member_token(people[ME][0])
    sub_id = pair(api, me, device.id).json()["id"]
    r = send_test(api, me, device.id)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"conversation_masked": device.masked}
    # One satellite message, with the test's own text.
    (post,) = device.garmin.posts
    assert json.loads(post.content)["ReplyMessage"] == messages.TEST_MESSAGE
    # Not an alert: no cooldown starts and no snapshot is logged.
    assert memory_db.get(Subscription, sub_id).last_alerted_at is None
    assert memory_db.query(AlertLog).count() == 0


def test_a_waiting_inreach_can_be_tested_before_it_is_paired(
    api, admin_is_me, people, device, memory_db
):
    assert send_test(api, member_token(people[ME][0]), device.id).status_code == 200
    assert len(device.garmin.posts) == 1
    assert memory_db.query(Subscription).filter_by(channel="inreach").count() == 0


def test_no_test_is_sent_when_inreach_is_off(
    api, admin_is_me, people, device, monkeypatch
):
    monkeypatch.setattr(
        inreach, "settings", Settings(_env_file=None, inreach_base_url=GARMIN)
    )
    r = send_test(api, member_token(people[ME][0]), device.id)
    assert r.status_code == 503 and "INREACH_REPLY_ADDRESS" in r.json()["detail"]
    # Nothing is pretended, and none of the day's tests is used up.
    assert device.garmin.posts == [] and not admin._test_budget._calls


def test_no_test_goes_to_an_unknown_or_closed_inreach(
    api, admin_is_me, people, device, memory_db
):
    me = member_token(people[ME][0])
    assert send_test(api, me, device.id + 1).status_code == 404
    pair(api, me, device.id)
    memory_db.query(Recipient).filter_by(channel="inreach").one().barred_at = utcnow()
    memory_db.commit()
    closed = send_test(api, me, device.id)
    assert closed.status_code == 409 and "closed" in closed.json()["detail"]
    assert device.garmin.posts == []


def test_test_messages_are_limited(api, admin_is_me, people, device):
    """Each one costs the device's owner a message."""
    me = member_token(people[ME][0])
    assert [send_test(api, me, device.id).status_code for _ in range(2)] == [200, 200]
    third = send_test(api, me, device.id)
    assert third.status_code == 429 and int(third.headers["retry-after"]) > 0
    assert len(device.garmin.posts) == 2


@pytest.mark.parametrize(
    "answers, posts",
    [
        # Refused twice: the one retry the channel allows, then it gives up.
        ([httpx.Response(500, text="no"), httpx.Response(500, text="no")], 2),
        # A timeout may have been delivered, and billed: never sent again.
        ([httpx.ReadTimeout("slow")], 1),
        # An error that names the conversation: the answer must not.
        ([httpx.ConnectError(f"no route for {CONV['ConversationId']}")] * 2, 2),
    ],
)
def test_a_test_that_garmin_does_not_confirm_says_so(
    api, admin_is_me, people, device, answers, posts
):
    device.garmin.post_responses = list(answers)
    r = send_test(api, member_token(people[ME][0]), device.id)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert device.masked in detail and "may still arrive" in detail
    assert device.key not in r.text
    assert len(device.garmin.posts) == posts


# ── Adding and removing places ────────────────────────────────────────────────


def add_place(api, who, place="64.2,-21.9"):
    return api.post(
        "/api/member/subscriptions", headers=bearer(who), json={"place": place}
    )


def remove_place(api, who, sub):
    return api.delete(f"/api/member/subscriptions/{sub.id}", headers=bearer(who))


def test_a_member_adds_a_place(api, on, people, places, memory_db):
    who, home = people[ME]
    r = add_place(api, who, "  Snowville ")
    assert r.status_code == 201
    assert [s["address"] for s in r.json()["subscriptions"]] == [
        "Logan, UT",
        "Snowville",
    ]
    new = memory_db.query(Subscription).order_by(Subscription.id.desc()).first()
    assert (new.channel, new.recipient, new.recipient_id) == ("email", ME, who.id)
    assert (new.address, new.lat, new.lon) == ("Snowville", *SNOWVILLE)
    assert (new.threshold, new.active, new.max_drive_minutes) == (30.0, True, None)
    # Nobody else's page changed.
    other = api.get("/api/member/me", headers=bearer(people[OTHER][0])).json()
    assert [s["address"] for s in other["subscriptions"]] == ["Bozeman, MT"]


def test_a_picked_place_is_used_as_picked(
    api, on, night, people, memory_db, monkeypatch
):
    """The spot of a suggestion is kept: its name is not looked up, nor counted as a search."""
    monkeypatch.setattr(member, "_place_budget", common.Budget(1, 1))
    who = people[ME][0]
    picked = {"lat": 41.93, "lon": -112.71}
    body = {"place": "Snowville, Utah, United States", "spot": picked}
    r = api.post("/api/member/subscriptions", headers=bearer(who), json=body)
    assert r.status_code == 201
    new = memory_db.query(Subscription).order_by(Subscription.id.desc()).first()
    assert (new.address, new.lat, new.lon) == (body["place"], 41.93, -112.71)
    seen = {"observed_at": f"{NIGHT.isoformat()}Z", "saw_aurora": False}
    seen |= {"location": body["place"], "spot": picked}
    r = api.post("/api/member/observations", headers=bearer(who), json=seen)
    assert r.status_code == 201
    obs = memory_db.query(Observation).one()
    assert (obs.place, obs.lat, obs.lon) == (body["place"], 41.93, -112.71)
    for wrong in ({"place": " "}, {"spot": {"lat": 91, "lon": 0}}, {"spot": {}}):
        r = api.post(
            "/api/member/subscriptions", headers=bearer(who), json=body | wrong
        )
        assert r.status_code == 422, wrong
    page = api.get("/static/account.js").text
    assert '? $("report-other").picked : undefined' in page


def test_a_place_is_added_once_and_a_page_holds_five(api, on, people, memory_db):
    who = people[ME][0]
    assert add_place(api, who, "41.7,-111.8").status_code == 409  # Logan, UT: there
    for i in range(4):
        assert add_place(api, who, f"6{i}.5,-21.9").status_code == 201
    full = add_place(api, who)
    assert full.status_code == 409 and "5 places" in full.json()["detail"]
    assert memory_db.query(Subscription).filter_by(recipient_id=who.id).count() == 5


@pytest.mark.parametrize(
    ("place", "status"),
    [("", 422), ("   ", 422), ("Nowhere at all", 422), ("40.7,-1119", 422),
     ("The search is down", 502)],
)  # fmt: skip
def test_a_place_that_is_not_found_is_not_added(
    api, on, people, memory_db, monkeypatch, place, status
):
    def geocode(text):
        if text == "Nowhere at all":
            raise ValueError("Could not geocode address")
        if text == "The search is down":
            raise TimeoutError("Nominatim did not answer")
        return json_api.geocode(text)  # "lat,lon": no network

    monkeypatch.setattr(common, "geocode", geocode)
    r = add_place(api, people[ME][0], place)
    assert r.status_code == status
    # It tells the page to offer US addresses.
    assert r.headers.get("X-Place") == (
        "not-found" if place and status == 422 else None
    )
    assert memory_db.query(Subscription).count() == len(people)


def test_a_place_is_not_added_under_an_address_that_moved_during_the_lookup(
    api, on, people, memory_db, monkeypatch
):
    """The lookup can take seconds, and an email change replaces the token."""
    who = people[ME][0]
    token = bearer(who)

    def geocode(text):
        # Another request's write: this one's copy of the row is not told.
        memory_db.connection().exec_driver_sql(
            "UPDATE recipients SET manage_token = 'replaced-by-a-confirmed-change' "
            f"WHERE id = {who.id}"
        )
        return json_api.geocode(text)

    monkeypatch.setattr(common, "geocode", geocode)
    r = api.post(
        "/api/member/subscriptions", headers=token, json={"place": "64.2,-21.9"}
    )
    assert r.status_code == 401
    assert memory_db.query(Subscription).count() == len(people)


def test_a_member_removes_a_place_and_its_history_stays(
    api, admin_is_me, night, people, memory_db
):
    who, home = people[ME]
    snapshot = AlertLog(subscription_id=home.id, visibility_score=40.0)
    memory_db.add(snapshot)
    memory_db.commit()
    r = remove_place(api, who, home)
    assert r.status_code == 200 and r.json()["subscriptions"] == []
    memory_db.refresh(home)
    # Kept, switched off: its snapshots stay its own and its id is not reused.
    assert home.removed_at is not None and home.active is False
    assert memory_db.get(AlertLog, snapshot.id).subscription_id == home.id
    # Gone from every route of the page, like an id that never was.
    url = f"/api/member/subscriptions/{home.id}"
    assert api.patch(url, headers=bearer(who), json={"active": True}).status_code == 404
    assert remove_place(api, who, home).status_code == 404
    assert report(api, who, home.id).status_code == 404
    memory_db.refresh(home)
    assert home.active is False
    # The admin's list leaves it out too.
    seen = api.get("/api/admin/overview", headers=member_token(who)).json()
    assert home.id not in {s["id"] for s in seen["subscriptions"]}
    assert len(seen["subscriptions"]) == len(people) - 1


def test_a_member_cannot_remove_another_recipients_place(api, on, people, memory_db):
    theirs = people[OTHER][1]
    r = remove_place(api, people[ME][0], theirs)
    assert r.status_code == 404
    memory_db.refresh(theirs)
    assert theirs.removed_at is None and theirs.active is True


def test_a_removed_place_comes_back_as_the_same_row(api, on, people, memory_db):
    who, home = people[ME]
    home.threshold, home.max_drive_minutes = 55.0, 90
    memory_db.commit()
    assert remove_place(api, who, home).status_code == 200
    # Removed places are not counted: four more fit, and then it is the fifth.
    for i in range(4):
        assert add_place(api, who, f"6{i}.5,-21.9").status_code == 201
    r = add_place(api, who, "41.7,-111.8")
    assert r.status_code == 201
    back = next(s for s in r.json()["subscriptions"] if s["id"] == home.id)
    # Under the name typed now, with the settings it had.
    assert (back["address"], back["threshold"], back["max_drive_minutes"]) == (
        "41.7,-111.8", 55.0, 90,
    )  # fmt: skip
    assert back["active"] is True
    assert memory_db.query(Subscription).filter_by(recipient_id=who.id).count() == 5


def test_the_page_has_the_place_form_and_a_remove_button(api, on):
    page = api.get("/account").text
    assert 'id="place-form"' in page and 'id="place-name"' in page
    script = api.get("/static/account.js").text
    assert 'api("POST", "/api/member/subscriptions", { place: name, spot:' in script
    assert 'spot: $("place-name").picked })' in script
    assert 'api("DELETE", "/api/member/subscriptions/" + sub.id)' in script


# ── Notifications from the site ───────────────────────────────────────────────

FCM = "https://fcm.googleapis.com/fcm/send/"
CHROME = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"


@pytest.fixture
def pushes(memory_db, monkeypatch):
    """Notifications on, with keys: what would go to a push service lands in the list."""
    for name, value in (
        ("vapid_private_key", "private"),
        ("vapid_public_key", "BPublicKey"),
        ("vapid_subject", "mailto:host@example.net"),
    ):
        monkeypatch.setattr(settings, name, value)
    sent = []
    notifier = push.PushNotifier(
        post=lambda **call: sent.append(call),
        session_factory=sessionmaker(bind=memory_db.get_bind()),
    )
    monkeypatch.setitem(channels._REGISTRY, "push", notifier)
    return sent


# A device's keys as a browser gives them: a point on the P-256 curve in 65
# bytes and 16 bytes, base64url without padding.
P256DH = "BGXeFf7LfsPN-1cPqHq3HOHxjonVl2sHBXzbv_X_hbdgZ9hQmLaQO62CvrDJiPefHylenBKFxYCxmYNhIO0bv34"
AUTH = "MDEyMzQ1Njc4OWFiY2RlZg"


def add_device(
    api, who, name="mine", agent=CHROME, endpoint=None, keys=None, place=None
):
    """What the page sends after a tap on "Turn on for this device"."""
    return api.post(
        "/api/member/push",
        headers=bearer(who) | {"User-Agent": agent},
        json={
            "endpoint": endpoint or FCM + name,
            "expirationTime": None,
            "keys": keys or {"p256dh": P256DH, "auth": AUTH},
            "subscription_id": place,
        },
    )


def this_device(api, who, name="mine"):
    """What the page asks at each visit of a browser with notifications on."""
    return api.post(
        "/api/member/push/this", headers=bearer(who), json={"endpoint": FCM + name}
    )


def alert_with_key(db, sub, key="one-time-key", minutes_ago=30) -> AlertLog:
    alert = AlertLog(
        subscription_id=sub.id,
        alerted=True,
        delivery_status="sent",
        push_key=key,
        checked_at=utcnow() - dt.timedelta(minutes=minutes_ago),
    )
    db.add(alert)
    db.commit()
    return alert


def test_the_page_gets_the_servers_key_only_when_it_sends_notifications(
    api, on, people, pushes, monkeypatch
):
    who = people[ME][0]
    assert api.get("/api/member/me", headers=bearer(who)).json()["push_key"] == (
        "BPublicKey"
    )
    for name in ("vapid_private_key", "vapid_public_key", "vapid_subject"):
        monkeypatch.setattr(settings, name, "")
    assert api.get("/api/member/me", headers=bearer(who)).json()["push_key"] is None
    # And a browser that asks anyway is told, with nothing kept.
    r = add_device(api, who)
    assert (r.status_code, r.json()["detail"]) == (
        409,
        "This server does not send notifications.",
    )
    assert api.post("/api/member/push/test", headers=bearer(who)).status_code == 409


def test_a_member_turns_notifications_on_for_a_phone_and_sees_only_their_own(
    api, on, people, pushes, memory_db
):
    who, other = people[ME][0], people[OTHER][0]
    r = add_device(api, who)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    (mine,) = r.json()["devices"]
    assert r.json()["this"] == mine["id"]
    assert (mine["label"], mine["last_sent_at"], mine["gone"]) == (
        "Chrome on Android",
        None,
        False,
    )
    assert mine["created_at"].endswith(("Z", "+00:00"))
    # Not the address or the keys: the page has no use for them.
    assert "fcm.googleapis.com" not in r.text and P256DH not in r.text
    assert AUTH not in r.text
    add_device(api, other, "theirs")
    assert api.get("/api/member/push", headers=bearer(who)).json() == {
        "devices": [mine],
        "this": None,
    }
    row = memory_db.query(PushDevice).filter_by(recipient_id=who.id).one()
    assert (row.endpoint, row.p256dh, row.auth) == (FCM + "mine", P256DH, AUTH)


def test_a_second_tap_on_the_same_browser_is_the_same_device(
    api, on, people, pushes, memory_db
):
    who, other = people[ME][0], people[OTHER][0]
    first = add_device(api, who).json()
    device = memory_db.query(PushDevice).one()
    device.gone_at = utcnow()  # its push service once said it was gone
    memory_db.commit()
    again = add_device(api, who).json()
    assert again["this"] == first["this"] and len(again["devices"]) == 1
    assert again["devices"][0]["gone"] is False
    # Someone else signs in on that browser and taps: the device is theirs now.
    moved = add_device(api, other).json()
    assert moved["this"] == first["this"]
    assert api.get("/api/member/push", headers=bearer(who)).json()["devices"] == []
    assert memory_db.query(PushDevice).count() == 1


def test_a_visit_says_which_device_the_browser_is_and_never_adds_one(
    api, on, people, pushes, memory_db
):
    who, other = people[ME][0], people[OTHER][0]
    mine = add_device(api, who).json()["this"]
    add_device(api, who, "tablet")
    r = this_device(api, who)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["this"] == mine and len(r.json()["devices"]) == 2
    assert "fcm.googleapis.com" not in r.text
    # Removed from the tablet: the phone's next visit does not bring it back.
    api.delete(f"/api/member/push/{mine}", headers=bearer(who))
    after = this_device(api, who).json()
    assert after["this"] is None and len(after["devices"]) == 1
    assert memory_db.query(PushDevice).filter_by(endpoint=FCM + "mine").count() == 0
    # Nor does a visit take someone else's device, or wake one that is gone.
    theirs = add_device(api, other, "theirs").json()["this"]
    assert this_device(api, who, "theirs").json()["this"] is None
    row = memory_db.get(PushDevice, theirs)
    row.gone_at = utcnow()
    memory_db.commit()
    (shown,) = this_device(api, other, "theirs").json()["devices"]
    assert shown["gone"] is True
    memory_db.refresh(row)
    assert (row.recipient_id, row.gone_at is not None) == (other.id, True)
    # Only the tap on "Turn on for this device" does.
    assert add_device(api, who).json()["this"] is not None


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": "x", "auth": AUTH},
        {"p256dh": P256DH, "auth": "x"},
        {"p256dh": P256DH, "auth": AUTH[:-2]},  # 15 bytes
        {"p256dh": P256DH[:-2], "auth": AUTH},  # 64 bytes
        # 65 bytes that are no point on the curve.
        {"p256dh": "BAEB" + "AQEB" * 20 + "AQE", "auth": AUTH},
        # The short form of a point: browsers give the long one.
        {"p256dh": "AmXeFf7LfsPN-1cPqHq3HOHxjonVl2sHBXzbv_X_hbdg", "auth": AUTH},
        # Other characters between the right ones, which a lenient reader skips.
        {"p256dh": P256DH[:40] + "!!!!" + P256DH[40:], "auth": AUTH},
        {"p256dh": P256DH, "auth": "é" * 22},
    ],
)
def test_keys_no_notification_could_be_sent_with_are_never_kept(
    api, on, people, pushes, memory_db, keys
):
    """They would fail at every alert, and no push service would ever say "gone"."""
    r = add_device(api, people[ME][0], keys=keys)
    assert r.status_code == 422
    assert P256DH not in r.text and AUTH not in r.text
    assert memory_db.query(PushDevice).count() == 0


def test_undoing_an_email_change_ends_the_notifications_of_every_device(
    api, on, smtp, people, pushes, memory_db
):
    """Whoever made the change may have added a phone of their own."""
    who, other = people[ME][0], people[OTHER][0]
    add_device(api, who)
    add_device(api, other, "theirs")
    token = moved(api, who)
    add_device(api, who, "the-intruders")
    assert memory_db.query(PushDevice).filter_by(recipient_id=who.id).count() == 2
    assert undo(api, token).status_code == 200
    assert [d.endpoint for d in memory_db.query(PushDevice)] == [FCM + "theirs"]


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://192.168.8.2/admin/api",
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.example.net/x",
    ],
)
def test_an_address_that_is_no_push_service_is_never_kept(
    api, on, people, pushes, memory_db, endpoint
):
    """The server POSTs to a device's address: it must not be a machine of the host's."""
    r = add_device(api, people[ME][0], endpoint=endpoint)
    assert r.status_code == 422 and "notification service" in r.json()["detail"]
    assert memory_db.query(PushDevice).count() == 0


def test_a_page_holds_ten_devices(api, on, people, pushes):
    who = people[ME][0]
    for i in range(10):
        assert add_device(api, who, f"d{i}").status_code == 200
    r = add_device(api, who, "one-more")
    assert r.status_code == 409 and "Remove one" in r.json()["detail"]
    # One that is already there is still refreshed.
    assert add_device(api, who, "d3").status_code == 200


def test_a_member_removes_a_device_and_never_someone_elses(
    api, on, people, pushes, memory_db
):
    who, other = people[ME][0], people[OTHER][0]
    mine = add_device(api, who).json()["this"]
    theirs = add_device(api, other, "theirs").json()["this"]
    r = api.delete(f"/api/member/push/{theirs}", headers=bearer(who))
    assert r.status_code == 404
    missing = api.delete("/api/member/push/999", headers=bearer(who))
    assert (missing.status_code, missing.json()) == (r.status_code, r.json())
    r = api.delete(f"/api/member/push/{mine}", headers=bearer(who))
    assert r.status_code == 200 and r.json() == {"devices": [], "this": None}
    assert [d.id for d in memory_db.query(PushDevice)] == [theirs]


def test_send_me_a_test_reaches_my_devices_and_asks_nothing(
    api, on, people, pushes, memory_db
):
    who, other = people[ME][0], people[OTHER][0]
    add_device(api, who)
    add_device(api, who, "tablet")
    add_device(api, other, "theirs")
    r = api.post("/api/member/push/test", headers=bearer(who))
    assert r.status_code == 200
    assert r.json() == {"detail": "Sent to 2 devices. It should show within a minute."}
    assert [c["subscription_info"]["endpoint"] for c in pushes] == [
        FCM + "mine",
        FCM + "tablet",
    ]
    # No key: the phone shows it without buttons and reports nothing.
    assert json.loads(pushes[0]["data"]) == {
        "title": "OpenNight test",
        "body": "Test. Aurora alerts for your places show up like this.",
    }
    # Not an alert: no snapshot, no cooldown.
    assert memory_db.query(AlertLog).count() == 0
    assert people[ME][1].last_alerted_at is None


def test_a_test_that_no_device_took_says_so_without_the_address(
    api, on, people, pushes, caplog
):
    who = people[ME][0]
    r = api.post("/api/member/push/test", headers=bearer(who))  # no device yet
    assert r.status_code == 502
    assert r.json()["detail"].startswith("No device took the test.")
    assert ME not in caplog.text


def test_tests_are_limited_for_the_whole_server(api, on, people, pushes, monkeypatch):
    who = people[ME][0]
    add_device(api, who)
    monkeypatch.setattr(member, "_push_test_budget", Budget(per_minute=1, per_day=5))
    assert api.post("/api/member/push/test", headers=bearer(who)).status_code == 200
    r = api.post("/api/member/push/test", headers=bearer(who))
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert len(pushes) == 1


def test_app_is_a_switch_of_each_place(api, on, people, memory_db):
    who, sub = people[ME]
    path = f"/api/member/subscriptions/{sub.id}"
    r = api.patch(path, headers=bearer(who), json={"notify": False})
    assert r.status_code == 200 and r.json()["notify"] is False
    memory_db.refresh(sub)
    # Only what was sent changed.
    assert (sub.notify, sub.active, sub.threshold) == (False, True, 30)
    r = api.patch(path, headers=bearer(who), json={"threshold": 40})
    assert r.json()["notify"] is False
    assert api.patch(path, headers=bearer(who), json={"notify": True}).json()["notify"]
    memory_db.refresh(people[OTHER][1])
    assert people[OTHER][1].notify is True


def test_email_is_a_switch_of_each_place_and_one_channel_stays_on(
    api, on, people, memory_db
):
    who, sub = people[ME]
    path = f"/api/member/subscriptions/{sub.id}"
    r = api.patch(path, headers=bearer(who), json={"email": False})
    assert r.status_code == 200 and r.json()["email"] is False
    r = api.patch(path, headers=bearer(who), json={"notify": False, "threshold": 40})
    assert r.status_code == 422 and "needs one channel" in r.json()["detail"]
    memory_db.refresh(sub)
    # Nothing of a refused change is kept.
    assert (sub.email, sub.notify, sub.threshold) == (False, True, 30)
    r = api.patch(path, headers=bearer(who), json={"notify": False, "email": True})
    assert (r.json()["email"], r.json()["notify"]) == (True, False)
    # Two requests at once can leave both off: the place can still be switched off.
    sub.email = False
    memory_db.commit()
    r = api.patch(path, headers=bearer(who), json={"active": False})
    assert r.status_code == 200 and r.json()["active"] is False


def test_the_first_device_adds_app_where_it_was_added_from(
    api, on, people, pushes, memory_db
):
    who, home = people[ME]
    add_place(api, who, "61.5,-21.9")
    cabin = memory_db.query(Subscription).filter_by(lat=61.5).one()

    def channels_on():
        me = api.get("/api/member/me", headers=bearer(who)).json()
        return me["has_device"], {
            s["id"]: (s["email"], s["notify"]) for s in me["subscriptions"]
        }

    # From a place: there alone.
    assert channels_on()[0] is False
    assert add_device(api, who, place=home.id).status_code == 200
    assert channels_on() == (True, {home.id: (True, True), cabin.id: (True, False)})
    # A second device changes no place but the one it is added from.
    path = f"/api/member/subscriptions/{home.id}"
    api.patch(path, headers=bearer(who), json={"email": False})
    add_device(api, who, "second")
    assert channels_on()[1] == {home.id: (False, True), cabin.id: (True, False)}
    add_device(api, who, "third", place=cabin.id)
    assert channels_on()[1] == {home.id: (False, True), cabin.id: (True, True)}
    # All gone, as their push services said: everything went by email since, so the
    # next first device brings back no "email off" from before.
    memory_db.query(PushDevice).update({PushDevice.gone_at: utcnow()})
    memory_db.commit()
    assert channels_on()[0] is False
    add_device(api, who, "new", place=cabin.id)
    assert channels_on()[1] == {home.id: (True, False), cabin.id: (True, True)}
    # And from the list of channels: every place.
    memory_db.query(PushDevice).delete()
    memory_db.commit()
    add_device(api, who)
    assert channels_on()[1] == {home.id: (True, True), cabin.id: (True, True)}
    # Nobody else's place can be named, and nothing is kept then.
    memory_db.query(PushDevice).delete()
    memory_db.commit()
    assert add_device(api, who, place=people[OTHER][1].id).status_code == 404
    assert memory_db.query(PushDevice).count() == 0


def test_a_second_tab_adding_the_same_first_device_is_told_so(
    api, on, people, pushes, memory_db, monkeypatch
):
    who = people[ME][0]
    # The other tab's row is there, but this request's look for it found none.
    add_device(api, who)
    query = member.Session.query

    def blind(self, *what):
        found = query(self, *what)
        return found.filter(False) if what == (PushDevice,) else found

    monkeypatch.setattr(member.Session, "query", blind)
    r = add_device(api, who)
    assert r.status_code == 409 and "just added" in r.json()["detail"]


def test_a_phone_says_it_showed_the_notification(api, on, people, memory_db):
    alert = alert_with_key(memory_db, people[ME][1])
    unknown = api.post("/api/member/push/shown", json={"key": "nobody-has-this"})
    r = api.post("/api/member/push/shown", json={"key": "one-time-key"})
    assert (r.status_code, r.content) == (204, b"")
    # A key nobody has is answered like the real one.
    assert (unknown.status_code, unknown.content, unknown.headers["cache-control"]) == (
        r.status_code,
        r.content,
        r.headers["cache-control"],
    )
    memory_db.refresh(alert)
    first = alert.push_shown_at
    assert first is not None
    # A second phone of the same member: the first time stays.
    api.post("/api/member/push/shown", json={"key": "one-time-key"})
    memory_db.refresh(alert)
    assert alert.push_shown_at == first


@pytest.mark.parametrize("saw", [True, False])
def test_the_key_answers_its_alert_as_a_reply_does_without_a_sign_in(
    api, on, people, memory_db, saw
):
    who, sub = people[ME]
    alert = alert_with_key(memory_db, sub)
    # A later alert of theirs: the key still answers the one it came with.
    alert_with_key(memory_db, sub, key="a-later-key", minutes_ago=5)
    answer = {"key": "one-time-key", "saw_aurora": saw}
    r = api.post("/api/member/push/answer", json=answer)
    assert (r.status_code, r.content) == (204, b"")
    obs = memory_db.query(Observation).one()
    assert (obs.saw_aurora, obs.source, obs.recipient) == (saw, "push_reply", ME)
    assert (obs.alert_log_id, obs.subscription_id) == (alert.id, sub.id)
    # The other button afterwards: one label for the snapshot, the newest answer.
    api.post("/api/member/push/answer", json=answer | {"saw_aurora": not saw})
    memory_db.expire_all()
    assert [o.saw_aurora for o in memory_db.query(Observation)] == [not saw]
    # It is on the member's own page like any other report.
    mine = api.get("/api/member/observations", headers=bearer(who)).json()
    assert [o["saw_aurora"] for o in mine] == [not saw]


@pytest.mark.parametrize("why", ["unknown", "too old", "closed account", "not sent"])
def test_a_key_that_answers_nothing_is_answered_the_same(
    api, on, people, memory_db, why
):
    who, sub = people[ME]
    alert = alert_with_key(
        memory_db, sub, minutes_ago=25 * 60 if why == "too old" else 30
    )
    if why == "closed account":
        who.barred_at = utcnow()
    elif why == "not sent":
        alert.alerted = False
    memory_db.commit()
    key = "someone-elses-guess" if why == "unknown" else "one-time-key"
    r = api.post("/api/member/push/answer", json={"key": key, "saw_aurora": True})
    assert (r.status_code, r.content) == (204, b"")
    assert memory_db.query(Observation).count() == 0


def test_the_keys_routes_are_limited_for_the_whole_server(
    api, on, people, memory_db, monkeypatch
):
    alert_with_key(memory_db, people[ME][1])
    monkeypatch.setattr(member, "_shown_budget", Budget(per_minute=1, per_day=5))
    monkeypatch.setattr(member, "_answer_budget", Budget(per_minute=1, per_day=5))
    mine = {"key": "one-time-key", "saw_aurora": True}
    assert api.post("/api/member/push/shown", json={"key": "x"}).status_code == 204
    assert api.post("/api/member/push/shown", json=mine).status_code == 429
    assert (
        api.post("/api/member/push/answer", json=mine | {"key": "x"}).status_code == 204
    )
    assert api.post("/api/member/push/answer", json=mine).status_code == 429
    assert memory_db.query(Observation).count() == 0


def test_a_notifications_key_is_never_part_of_an_address(api, on):
    """The server's access log keeps addresses, for as long as the key works."""
    paths = [r.path for r in main.app.routes if "/push/" in r.path]
    assert paths and not any("{key}" in p or "{token}" in p for p in paths)
    assert api.post("/api/member/push/shown/one-time-key").status_code in (404, 405)
    # A key that is too long is refused without being sent back.
    r = api.post("/api/member/push/shown", json={"key": "k" * 101})
    assert r.status_code == 422 and "kkkk" not in r.text


@pytest.mark.parametrize(
    ("agent", "label"),
    [
        (CHROME, "Chrome on Android"),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 Version/18.2 Mobile/15E148 Safari/604.1",
            "Safari on iPhone",
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0",
            "Edge on Windows",
        ),
        (
            "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
            "Firefox on Linux",
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.1 Safari/605.1.15",
            "Safari on Mac",
        ),
        ("curl/8.5", "Browser"),
        ("", "Browser"),
    ],
)
def test_a_device_is_named_after_its_browser(agent, label):
    assert member._device_label(agent) == label


def test_the_address_is_changed_under_account_not_under_email():
    page = (common.STATIC_DIR / "account.html").read_text()
    email = page[page.index("<h3>Email</h3>") : page.index('id="app-channel"')]
    account = page[page.index('id="account-actions"') :]
    account = account[: account.index("</div>")]
    # One address is the account's and where the mail goes: it is changed where
    # the sign-in is, and the channel says where that is.
    assert 'id="change-email"' in account and 'id="sign-out"' in account
    assert "<button" not in email
    assert 'Set by your account. To change it, press "Change address", above.' in email
    assert page.count('id="change-email"') == 1


def test_the_service_worker_is_served_for_the_whole_site(api, on):
    r = api.get("/static/sw.js")
    assert r.status_code == 200
    # Under /static/ a worker may serve only that folder unless its file says more.
    assert r.headers["service-worker-allowed"] == "/"
    assert r.headers["cache-control"] == "no-cache"
    assert "javascript" in r.headers["content-type"]
    # Only that file, and the pages allow a worker from this site alone.
    assert "service-worker-allowed" not in api.get("/static/account.js").headers
    assert "worker-src 'self'" in common.CONTENT_SECURITY_POLICY
    assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
    # It takes no page request: the site loads as it does without it.
    assert '"fetch"' not in r.text and "innerHTML" not in r.text
    js = api.get("/static/account.js").text
    assert 'register("/static/sw.js", { scope: "/" })' in js
    # Asked only after a tap.
    assert js.count("requestPermission") == 1
    page = api.get("/static/account.html").text
    for part in (
        'id="app-channel" hidden',
        'id="push-test" hidden',
    ):
        assert part in page
    assert 'id="confirm-no" hidden' in page and 'id="confirm-skip" hidden' in page


def test_the_worker_shows_every_push_says_so_and_takes_the_answer():
    seen = _run_node(
        f"const SW = {json.dumps((common.STATIC_DIR / 'sw.js').read_text())};"
        + """
const shown = [], fetched = [], opened = [], closed = [], waits = [], on = {};
let online = true;
globalThis.setTimeout = (f, ms) => { waits.push(ms); f(); };
globalThis.self = {
  addEventListener: (type, f) => { on[type] = f; },
  registration: {
    showNotification: async (title, o) => { shown.push(Object.assign({ title }, o)); },
    // What the phone still shows under a tag: the newest of it.
    getNotifications: async ({ tag }) => shown.filter(n => n.tag === tag).slice(-1)
      .map(n => ({ close() { closed.push(n.body); } })),
  },
  clients: { openWindow: async url => { opened.push(url); } },
};
globalThis.fetch = async (path, opts) => {
  fetched.push([opts.method, path, opts.body || null]);
  if (!online) throw new Error("offline");
  return { ok: true };
};
new Function(SW)();
const run = async (type, ev) => { let done; ev.waitUntil = p => { done = p; }; on[type](ev); await done; };
const tap = (action, key) => run("notificationclick", { action, notification: { data: { key }, close() {} } });
(async () => {
  await run("push", { data: { json: () => ({ title: "Aurora alert", body: "N Utah: 72% chance.", key: "k/1" }) } });
  await run("push", { data: { json: () => ({ title: "OpenNight test", body: "Test." }) } });
  await run("push", { data: null });
  const pushed = { shown: shown.splice(0), fetched: fetched.splice(0) };
  await tap("", "k/1");
  await tap("", null);
  await tap("yes", "k/1");
  const kept = closed.length;  // the worker stays awake until the thanks is closed
  await tap("no", "k/1");
  online = false;
  await tap("no", "k/1");
  console.log(JSON.stringify({ pushed, shown, fetched, opened, closed, waits, kept }));
})();
"""
    )
    alert, test, empty = seen["pushed"]["shown"]
    assert (alert["title"], alert["body"], alert["data"]) == (
        "Aurora alert",
        "N Utah: 72% chance.",
        {"key": "k/1"},
    )
    assert alert["actions"] == [
        {"action": "yes", "title": "Saw it"},
        {"action": "no", "title": "Looked, didn't see it"},
    ]
    # The member's own test has nothing to answer and reports nothing.
    assert (test["title"], test["data"]) == ("OpenNight test", {"key": None})
    assert "actions" not in test
    # A push it cannot read is shown all the same: an iPhone counts silent ones.
    assert (empty["title"], empty["body"]) == ("OpenNight", "")
    # The key goes in the body: an address would keep it in the server's log.
    assert seen["pushed"]["fetched"] == [
        ["POST", "/api/member/push/shown", '{"key":"k/1"}']
    ]
    # A tap on the notification opens the page with the three answers.
    assert seen["opened"] == ["/account#alert=k%2F1", "/account"]
    # A button answers without the page, and says what became of the answer.
    answer = "/api/member/push/answer"
    assert seen["fetched"] == [
        ["POST", answer, '{"key":"k/1","saw_aurora":true}'],
        ["POST", answer, '{"key":"k/1","saw_aurora":false}'],
        ["POST", answer, '{"key":"k/1","saw_aurora":false}'],
    ]
    saved, _, lost = seen["shown"]
    # The server answers the same for an alert too old to count: no more is claimed.
    assert saved["body"] == (
        "Thank you. Your answer counts if the alert came in the last 24 hours."
    )
    assert saved["data"] == {"key": None}
    # One that did not get through keeps the key: a tap opens the page to answer.
    assert "did not get through" in lost["body"] and lost["data"] == {"key": "k/1"}
    # The thanks goes by itself after a few seconds, or the dot on the app's icon
    # would stay for it.  The one that did not get through waits for its tap.
    assert seen["waits"] == [4000, 4000]
    assert seen["closed"] == [saved["body"], saved["body"]]
    # Within the event: a browser may stop the worker once the event is over.
    assert seen["kept"] == 1


def test_the_page_turns_notifications_on_only_after_a_tap_and_lists_the_devices():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const calls = [], created = [];
document.createElement = () => { const e = new El(); created.push(e); return e; };
let sub = null, registered = false, permission = "denied", devices = [];
const made = {
  endpoint: "https://fcm.googleapis.com/x",
  toJSON: () => ({ endpoint: "https://fcm.googleapis.com/x", keys: { p256dh: "p", auth: "a" } }),
  unsubscribe: async () => { calls.push("unsubscribe"); sub = null; return true; },
};
const reg = { pushManager: {
  getSubscription: async () => sub,
  subscribe: async o => { calls.push("subscribe " + o.userVisibleOnly + " " + o.applicationServerKey.length); sub = made; return sub; },
} };
const browser = (userAgent, serviceWorker) =>
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: serviceWorker ? { userAgent, serviceWorker } : { userAgent } });
browser("Chrome Android", {
  getRegistration: async () => registered ? reg : undefined,
  register: async (url, o) => { calls.push("register " + url + " " + o.scope); registered = true; return reg; },
  ready: Promise.resolve(reg),
});
globalThis.PushManager = function () {};
globalThis.Notification = { requestPermission: async () => { calls.push("ask"); return permission; } };
globalThis.fetch = async (path, opts) => {
  calls.push(opts.method + " " + path + (opts.body ? " " + opts.body : ""));
  let body = { devices, this: null };
  if (path === "/api/member/me") body = { address: "me@example.com", subscriptions: [], alerted_sites: [], push_key: "BPub", has_device: devices.length > 0 };
  else if (path === "/api/member/observations") body = [];
  else if (path === "/api/member/push/test") body = { detail: "Sent to 1 device." };
  else if (path === "/api/member/push/this") body = { devices, this: devices.length ? 7 : null };
  else if (opts.method === "POST") { devices = [{ id: 7, label: "Chrome on Android", gone: false }]; body = { devices, this: 7 }; }
  else if (opts.method === "DELETE") { devices = []; body = { devices, this: null }; }
  return { status: 200, ok: true, headers: { get: () => null }, json: async () => body };
};
const look = () => ({ calls: calls.splice(0), dialog: !!$("app-dialog").open, on: !$("push-on").hidden,
  add: !$("app-here").hidden, channel: !$("app-channel").hidden, status: $("app-status").textContent, test: !$("push-test").hidden,
  note: $("app-note").textContent, steps: !$("app-steps").hidden,
  problem: $("app-problem").textContent, message: $("message").textContent });
const press = async id => { $(id).fire("click"); await tick(); return look(); };
(async () => {
  const out = {};
  new Function(ACCOUNT_JS)();
  await tick();
  out.opened = look();
  out.popup = await press("app-here");
  out.blocked = await press("push-on");
  permission = "granted";
  out.turned_on = await press("push-on");
  out.tested = await press("push-test");
  out.rows = created.filter(e => e.textContent.includes("Chrome on Android")).map(e => e.textContent);
  created.filter(e => e.textContent === "Remove").pop().fire("click");
  await tick();
  out.removed = look();
  // On again, and the page is opened again: it asks which device this is.
  await press("app-here");
  await press("push-on");
  const again = () => { for (const id in els) delete els[id]; new Function(ACCOUNT_JS)(); return tick().then(look); };
  out.visit = await again();
  // Removed from another browser meanwhile: the next visit adds nothing.
  devices = [];
  out.visit_after_removal = await again();
  await press("push-on");
  out.signed_out = await press("sign-out");
  out.still_subscribed = sub !== null;
  // The same page in a tab on an iPhone: no service worker there.
  for (const id in els) delete els[id];
  browser("Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X)");
  new Function(ACCOUNT_JS)();
  await tick();
  out.iphone = await press("app-here");
  console.log(JSON.stringify(out));
})();
"""
    )
    # Nothing is asked of the phone when the page opens, nor by the pop-up alone.
    opened = seen["opened"]
    assert sorted(opened["calls"]) == [
        "GET /api/member/me",
        "GET /api/member/observations",
        "GET /api/member/push",
    ]
    assert (opened["add"], opened["channel"]) == (True, True)
    # With no device the section is there too, and says so.
    assert opened["status"] == "Not set up"
    popup = seen["popup"]
    assert (popup["calls"], popup["dialog"], popup["on"]) == ([], True, True)
    assert popup["steps"] is False
    blocked = seen["blocked"]
    # Said in the pop-up, which covers the page's own message line.
    assert blocked["calls"] == ["ask"] and "blocked" in blocked["problem"]
    assert blocked["dialog"] is True
    on_ = seen["turned_on"]
    assert on_["calls"] == [
        "ask",
        "register /static/sw.js /",
        "subscribe true 3",
        'POST /api/member/push {"endpoint":"https://fcm.googleapis.com/x",'
        '"keys":{"p256dh":"p","auth":"a"}}',
        # Which places use App changed with it.
        "GET /api/member/me",
    ]
    assert (on_["dialog"], on_["add"], on_["channel"]) == (False, False, True)
    assert on_["test"] is True
    assert "App is on for this device" in on_["message"]
    assert seen["tested"]["calls"] == ["POST /api/member/push/test"]
    assert seen["tested"]["message"] == "Sent to 1 device."
    assert "Chrome on Android (this one)" in seen["rows"]
    # Removing this browser's own gives its address back first.
    removed = seen["removed"]
    assert removed["calls"] == ["unsubscribe", "DELETE /api/member/push/7"]
    assert (removed["add"], removed["test"]) == (True, False)
    assert "Your alerts come by email." in removed["message"]
    # A visit asks, by the address in the body, and the tap alone adds.
    lookup = 'POST /api/member/push/this {"endpoint":"https://fcm.googleapis.com/x"}'
    visit = seen["visit"]
    assert lookup in visit["calls"]
    assert not any(c.startswith("POST /api/member/push {") for c in visit["calls"])
    assert (visit["add"], visit["test"]) == (False, True)
    gone = seen["visit_after_removal"]
    assert lookup in gone["calls"]
    assert not any(c.startswith("POST /api/member/push {") for c in gone["calls"])
    # Not on for this member any more: it can be added again.
    assert (gone["add"], gone["test"]) == (True, False)
    # "Sign out" ends this browser's notifications, here and on the server.
    out = seen["signed_out"]
    assert out["calls"] == [
        "unsubscribe",
        "DELETE /api/member/push/7",
        "DELETE /api/member/token",
    ]
    assert (
        out["message"] == "Signed out on this browser. It gets no more notifications."
    )
    assert seen["still_subscribed"] is False
    # There the pop-up has the steps to install the app, and no button.
    iphone = seen["iphone"]
    assert (iphone["dialog"], iphone["on"], iphone["steps"]) == (True, False, True)
    assert "Home Screen" in iphone["note"]
    assert "POST /api/member/push" not in " ".join(iphone["calls"])


def test_a_place_saves_each_change_at_once_and_keeps_one_channel():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const sent = [], created = [];
document.createElement = () => { const e = new El(); created.push(e); return e; };
const place = { id: 3, address: "Logan, UT", lat: 41.7, lon: -111.8, score: 4, threshold: 30, max_drive_minutes: 120,
  sighting_km: null, active: true, notify: true, email: true };
let refuse = false, has_device = true, slow = null;
globalThis.fetch = async (path, opts) => {
  let body = [];
  if (path === "/api/member/me") body = { address: "me@example.com", subscriptions: [Object.assign({}, place)], alerted_sites: [], push_key: "BPub", has_device };
  else if (opts.method === "PATCH") {
    sent.push(JSON.parse(opts.body));
    const change = sent[sent.length - 1];
    if (slow) await slow();
    if (refuse) return { status: 422, ok: false, headers: { get: () => null }, json: async () => ({ detail: "No." }) };
    body = Object.assign(place, change);
  } else if (path.startsWith("/api/member/push")) body = { devices: has_device ? [{ id: 7, label: "Chrome on Android", gone: false }] : [], this: null };
  return { status: 200, ok: true, headers: { get: () => null }, json: async () => Object.assign(Array.isArray(body) ? [] : {}, body) };
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { userAgent: "x" } });
const open = () => { for (const id in els) delete els[id]; created.length = 0; new Function(ACCOUNT_JS)(); return tick(); };
const named = text => created.filter(e => e.textContent === text).pop();
const line = () => created.find(e => / by |^Off$/.test(e.textContent)).textContent;
const now = () => ({ line: line(), sent: sent.splice(0), message: $("message").textContent,
  email: named("Email").attrs["aria-pressed"], app: named("App").attrs["aria-pressed"] });
const press = async text => { named(text).fire("click"); await tick(); return now(); };
(async () => {
  const out = {};
  await open();
  out.opened = now();
  out.more = created.find(e => e.textContent.startsWith("More")).textContent;
  out.email_off = await press("Email");
  out.last = await press("App");
  // "Alert at": its slider is the first input with a range.
  const range = created.find(e => e.type === "range"), row = created.find(e => e.className === "slide");
  range.value = "45"; range.fire("input"); row.fire("change"); await tick();
  out.slid = now();
  // Two presses of an arrow key before the first is answered: its answer does not pull the slider back.
  const answers = [];
  slow = () => new Promise(done => answers.push(done));
  for (const v of ["46", "47"]) { range.value = v; range.fire("input"); row.fire("change"); }
  await tick();
  answers.shift()(); await tick();
  out.ahead = range.value;
  answers.shift()(); slow = null; await tick();
  out.caught_up = Object.assign(now(), { shows: range.value });
  range.value = "45"; range.fire("input"); row.fire("change"); await tick(); now();
  refuse = true;
  range.value = "60"; range.fire("input"); row.fire("change"); await tick();
  out.refused = Object.assign(now(), { shows: range.value });
  refuse = false;
  // The last device is gone: the server mails again, and the page says so.
  has_device = false;
  await open();
  out.no_device = Object.assign(now(), { app_hidden: named("App").hidden, add_hidden: named("+ App").hidden });
  out.only_email = await press("Email");
  const on = created.find(e => e.className === "switch");
  on.checked = false; on.fire("change"); await tick();
  out.off = now();
  console.log(JSON.stringify(out));
})();
"""
    )
    opened = seen["opened"]
    assert opened["line"] == "Now 4, alert at 30, sent by email and app"
    assert (opened["email"], opened["app"], opened["sent"]) == ("true", "true", [])
    assert seen["more"] == "More: drive up to 2 h"
    off = seen["email_off"]
    assert (off["sent"], off["line"]) == (
        [{"email": False}],
        "Now 4, alert at 30, sent by app",
    )
    # The last one stays on, and nothing is sent.
    assert seen["last"]["sent"] == [] and seen["last"]["app"] == "true"
    assert "needs one channel" in seen["last"]["message"]
    assert seen["slid"]["sent"] == [{"threshold": 45}]
    assert seen["slid"]["line"] == "Now 4, alert at 45, sent by app"
    assert seen["ahead"] == "47"
    caught_up = seen["caught_up"]
    assert caught_up["sent"] == [{"threshold": 46}, {"threshold": 47}]
    assert (caught_up["shows"], caught_up["line"]) == (
        "47",
        "Now 4, alert at 47, sent by app",
    )
    # After a refusal the page shows what the server has.
    refused = seen["refused"]
    assert (refused["sent"], refused["message"]) == ([{"threshold": 60}], "No.")
    assert (refused["line"], refused["shows"]) == (
        "Now 4, alert at 45, sent by app",
        "45",
    )
    gone = seen["no_device"]
    assert (gone["line"], gone["email"]) == (
        "Now 4, alert at 45, sent by email",
        "true",
    )
    assert (gone["app_hidden"], gone["add_hidden"]) == (True, False)
    assert seen["only_email"]["sent"] == []
    assert (seen["off"]["sent"], seen["off"]["line"]) == ([{"active": False}], "Off")


def test_the_page_a_notification_opens_has_three_answers_and_the_third_sends_nothing():
    seen = _run_node(
        f"const ACCOUNT_JS = {json.dumps((common.STATIC_DIR / 'account.js').read_text())};"
        + _ACCOUNT_PAGE
        + """
const calls = [];
globalThis.history = { replaceState(a, b, path) { location.hash = ""; calls.push("bar " + path); } };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.fetch = async (path, opts) => {
  calls.push(opts.method + " " + path + (opts.body ? " " + opts.body : ""));
  return { status: 204, ok: true, headers: { get: () => null }, json: async () => { throw new Error("no body"); } };
};
const look = () => ({ calls: calls.splice(0), card: !$("confirm").hidden, title: $("confirm-title").textContent,
  buttons: ["confirm-yes", "confirm-no", "confirm-skip"].filter(id => !$(id).hidden).map(id => $(id).textContent || id),
  message: $("message").textContent });
const open = async (hash, button) => {
  for (const id in els) delete els[id];
  location.hash = hash;
  new Function(ACCOUNT_JS)();
  await tick();
  const opened = look();
  if (button) { $(button).fire("click"); await tick(); }
  return [opened, look()];
};
(async () => {
  const out = {};
  out.yes = await open("#alert=k1", "confirm-yes");
  out.no = await open("#alert=k1", "confirm-no");
  out.skip = await open("#alert=k1", "confirm-skip");
  out.stop = await open("#stop=tok");
  console.log(JSON.stringify(out));
})();
"""
    )
    opened, done = seen["yes"]
    assert (opened["card"], opened["title"], opened["calls"]) == (
        True,
        "Did you see the aurora?",
        [],
    )
    # The two others have their words in the page itself.
    assert opened["buttons"] == ["Saw it", "confirm-no", "confirm-skip"]
    post = 'POST /api/member/push/answer {"key":"k1","saw_aurora":'
    assert done["calls"] == [post + "true}", "bar /account"]
    assert done["message"].startswith("Thank you.")
    assert seen["no"][1]["calls"] == [post + "false}", "bar /account"]
    # "Didn't look" is not a "no": nothing goes to the server.
    skipped = seen["skip"][1]
    assert skipped["calls"] == ["bar /account"]
    assert skipped["message"] == "OK. Nothing was logged."
    # The links in the mails keep their one button.
    assert seen["stop"][0]["buttons"] == ["Stop these emails"]
