"""
Tests for calibration ground-truth capture (opennight.observations + db.Observation).

All offline: an in-memory SQLite DB is built per test and the linking logic and
SMS reply parser are exercised directly.  The /report endpoint is covered with a
FastAPI TestClient against the same in-memory DB (no network: "lat,lon" locations
skip geocoding).
"""

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from opennight.db import AlertLog, Base, Observation, Subscription, get_db
from opennight.observations import parse_reply, record_observation


@pytest.fixture()
def db():
    """A fresh in-memory database session with all tables created."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _sub(db, phone="+15551234567") -> Subscription:
    sub = Subscription(
        channel="sms",
        recipient=phone,
        address="Fairbanks, AK",
        lat=64.8,
        lon=-147.7,
        threshold=30.0,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def _snapshot(db, sub, *, checked_at, alerted, score=50.0) -> AlertLog:
    row = AlertLog(
        subscription_id=sub.id,
        checked_at=checked_at,
        ovation_prob=40.0,
        kp_index=5.0,
        cloud_cover=10.0,
        aod=0.1,
        elevation_m=136.0,
        horizon_deg=2.0,
        bortle=4.0,
        moon_illumination=0.2,
        pwv_mm=8.0,
        visibility_score=score,
        alerted=alerted,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ── Reply parser ──────────────────────────────────────────────────────────────


class TestParseReply:
    @pytest.mark.parametrize("body", ["Y", "yes", "Yeah!", "  SAW it ", "seen", "1"])
    def test_affirmative(self, body):
        assert parse_reply(body) is True

    @pytest.mark.parametrize("body", ["N", "no", "Nope.", "nothing", "clouds", "0"])
    def test_negative(self, body):
        assert parse_reply(body) is False

    @pytest.mark.parametrize("body", ["", "   ", "maybe", "what?", None])
    def test_unclassifiable(self, body):
        assert parse_reply(body) is None


# ── Linking strategies ────────────────────────────────────────────────────────


class TestLinking:
    def test_reply_links_to_latest_alerted_snapshot(self, db):
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        # An older alerted snapshot and a newer non-alerted one.
        old_alert = _snapshot(
            db, sub, checked_at=now - dt.timedelta(hours=2), alerted=True
        )
        _snapshot(db, sub, checked_at=now - dt.timedelta(minutes=10), alerted=False)

        obs = record_observation(
            db, saw_aurora=True, recipient=sub.recipient, link="reply"
        )

        # Should attach to the alert that was actually sent, not the latest check.
        assert obs.alert_log_id == old_alert.id
        assert obs.subscription_id == sub.id
        assert obs.saw_aurora is True

    def test_reply_links_to_the_alert_sent_not_another_location(self, db):
        """Two locations, one recipient: the cap alerted only the second one."""
        home = _sub(db)
        cabin = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        cycle = now - dt.timedelta(minutes=30)
        sent = _snapshot(db, cabin, checked_at=cycle, alerted=True, score=80.0)
        # Held back by the cap, and logged a moment later in the same cycle.
        _snapshot(
            db,
            home,
            checked_at=cycle + dt.timedelta(seconds=2),
            alerted=False,
            score=60.0,
        )
        # A later cycle with no alert at either location.
        _snapshot(
            db,
            home,
            checked_at=now - dt.timedelta(minutes=15),
            alerted=False,
            score=65.0,
        )

        obs = record_observation(
            db, saw_aurora=True, recipient=home.recipient, link="reply"
        )
        assert obs.alert_log_id == sent.id
        assert obs.subscription_id == cabin.id

    def test_reply_prefers_a_newer_alert_over_a_better_older_one(self, db):
        a, b = _sub(db), _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        _snapshot(
            db, a, checked_at=now - dt.timedelta(hours=8), alerted=True, score=90.0
        )
        newer = _snapshot(
            db, b, checked_at=now - dt.timedelta(hours=1), alerted=True, score=40.0
        )

        obs = record_observation(
            db, saw_aurora=True, recipient=a.recipient, link="reply"
        )
        assert obs.alert_log_id == newer.id

    def test_reply_ignores_another_recipients_alert(self, db):
        mine = _sub(db)
        theirs = _sub(db, phone="+15557654321")
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        _snapshot(
            db,
            theirs,
            checked_at=now - dt.timedelta(minutes=5),
            alerted=True,
            score=90.0,
        )

        obs = record_observation(
            db, saw_aurora=True, recipient=mine.recipient, link="reply"
        )
        assert obs.alert_log_id is None

    def test_second_reply_to_an_alert_replaces_the_first(self, db):
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        alert = _snapshot(db, sub, checked_at=now - dt.timedelta(hours=1), alerted=True)

        def reply(saw):
            return record_observation(
                db,
                saw_aurora=saw,
                recipient=sub.recipient,
                source="sms_reply",
                link="reply",
            )

        reply(True)
        corrected = reply(False)  # "N, sorry, it was clouds"
        assert corrected.saw_aurora is False and corrected.alert_log_id == alert.id
        assert db.query(Observation).count() == 1

        # The next alert gets its own label.
        _snapshot(db, sub, checked_at=now, alerted=True)
        reply(True)
        assert db.query(Observation).count() == 2

    def test_one_label_per_recipient_and_snapshot_however_it_arrived(self, db):
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        alert = _snapshot(db, sub, checked_at=now, alerted=True)

        def label(link, saw, **more):
            obs = record_observation(
                db, saw_aurora=saw, recipient=sub.recipient, link=link, **more
            )
            assert db.query(Observation).count() == 1
            assert obs.alert_log_id == alert.id
            return obs.saw_aurora, obs.intensity, obs.note, obs.source

        page = {"observed_at": now, "source": "member_page"}
        looked = label("nearest", True, intensity=2, note="arc", **page)
        # A bare Y that agrees leaves the report as it is, time looked included.
        assert label("reply", True, source="sms_reply") == looked
        assert db.query(Observation).one().observed_at == now
        # One that does not agree replaces it whole.
        assert label("reply", False, source="sms_reply") == (
            False,
            None,
            None,
            "sms_reply",
        )
        # And a report replaces a reply.
        assert label("nearest", True, intensity=3, **page) == (
            True,
            3,
            None,
            "member_page",
        )

    def test_reply_after_a_failed_alert_leaves_the_older_label_alone(self, db):
        """A send that timed out may have arrived: the reply may be about that one."""
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        sent_at = now - dt.timedelta(hours=7)
        sub.last_alerted_at = sent_at - dt.timedelta(milliseconds=5)
        alert = _snapshot(db, sub, checked_at=sent_at, alerted=True)

        def reply(saw, written=None):
            return record_observation(
                db,
                saw_aurora=saw,
                observed_at=written,
                recipient=sub.recipient,
                source="inreach_reply",
                link="reply",
            )

        first = reply(False)
        assert first.alert_log_id == alert.id

        sub.last_alerted_at = now - dt.timedelta(milliseconds=5)
        _snapshot(db, sub, checked_at=now, alerted=False)
        second = reply(True)
        assert second.id != first.id and second.alert_log_id is None
        db.refresh(first)
        assert first.saw_aurora is False

        # Written before the failed alert but read after it: still the older alert's.
        late = reply(True, written=now - dt.timedelta(hours=6))
        assert late.id == first.id and late.saw_aurora is True

    def test_reply_read_late_links_to_the_alert_it_was_written_after(self, db):
        # The mailbox was not read for three days, and another alert went out.
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        monday = now - dt.timedelta(days=3)
        answered = _snapshot(db, sub, checked_at=monday, alerted=True)
        _snapshot(db, sub, checked_at=now - dt.timedelta(hours=1), alerted=True)

        def reply(written):
            return record_observation(
                db,
                saw_aurora=True,
                observed_at=written,
                recipient=sub.recipient,
                source="email_reply",
                link="reply",
            )

        assert reply(monday + dt.timedelta(hours=1)).alert_log_id == answered.id
        # Written more than a day after its alert and before the next: neither.
        assert reply(monday + dt.timedelta(hours=30)).alert_log_id is None

    @pytest.mark.parametrize(
        "clock_error", [dt.timedelta(minutes=-3), dt.timedelta(days=2)]
    )
    def test_reply_from_a_wrong_clock_links_to_its_alert(self, db, clock_error):
        # Written a minute after the alert; three minutes slow is two before it.
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        sent_at = now - dt.timedelta(minutes=2)
        alert = _snapshot(db, sub, checked_at=sent_at, alerted=True)
        obs = record_observation(
            db,
            saw_aurora=True,
            observed_at=sent_at + dt.timedelta(minutes=1) + clock_error,
            recipient=sub.recipient,
            source="email_reply",
            link="reply",
        )
        assert obs.alert_log_id == alert.id
        assert obs.observed_at <= dt.datetime.now(dt.UTC).replace(tzinfo=None)

    def test_unlinked_replies_are_each_kept(self, db):
        for _ in range(2):
            record_observation(
                db,
                saw_aurora=True,
                recipient="+15550001111",
                source="sms_reply",
                link="reply",
            )
        assert db.query(Observation).count() == 2

    def test_nearest_links_to_closest_in_time(self, db):
        sub = _sub(db)
        base = dt.datetime(2026, 1, 15, 6, 0)
        far = _snapshot(db, sub, checked_at=base - dt.timedelta(hours=2), alerted=False)
        near = _snapshot(
            db, sub, checked_at=base + dt.timedelta(minutes=20), alerted=False
        )

        obs = record_observation(
            db,
            saw_aurora=True,
            recipient=sub.recipient,
            observed_at=base,
            link="nearest",
        )
        assert obs.alert_log_id == near.id
        assert obs.alert_log_id != far.id

    def test_nearest_outside_window_stays_unlinked(self, db):
        sub = _sub(db)
        base = dt.datetime(2026, 1, 15, 6, 0)
        _snapshot(db, sub, checked_at=base - dt.timedelta(hours=10), alerted=False)

        obs = record_observation(
            db,
            saw_aurora=False,
            recipient=sub.recipient,
            observed_at=base,
            link="nearest",
        )
        assert obs.alert_log_id is None

    def test_reply_ignores_alerts_older_than_window(self, db):
        sub = _sub(db)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        _snapshot(db, sub, checked_at=now - dt.timedelta(days=3), alerted=True)

        obs = record_observation(
            db, saw_aurora=True, recipient=sub.recipient, link="reply"
        )
        assert obs.alert_log_id is None

    def test_adhoc_report_without_subscription_is_stored(self, db):
        obs = record_observation(
            db,
            saw_aurora=True,
            lat=61.2,
            lon=-149.9,
            link="nearest",
            source="report_api",
        )
        assert obs.id is not None
        assert obs.alert_log_id is None
        assert obs.lat == 61.2

    def test_aware_datetime_is_normalised_to_naive(self, db):
        sub = _sub(db)
        aware = dt.datetime(2026, 1, 15, 6, 0, tzinfo=dt.UTC)
        obs = record_observation(
            db, saw_aurora=True, recipient=sub.recipient, observed_at=aware
        )
        assert obs.observed_at.tzinfo is None


# ── /report endpoint ──────────────────────────────────────────────────────────


class TestReportEndpoint:
    def test_report_creates_observation(self, db, monkeypatch, admin_auth):
        from fastapi.testclient import TestClient

        import opennight.main as main

        # Point the app's DB dependency at the in-memory session and disable the
        # scheduler/geocode-cache side effects of the lifespan.
        monkeypatch.setattr(main, "init_db", lambda: None)
        monkeypatch.setattr(main, "init_cache", lambda: None)
        monkeypatch.setattr(main.scheduler, "start", lambda: None)
        monkeypatch.setattr(main.scheduler, "shutdown", lambda **_: None)

        def _override_db():
            yield db

        main.app.dependency_overrides[get_db] = _override_db

        try:
            with TestClient(main.app) as client:
                client.auth = admin_auth
                resp = client.post(
                    "/report",
                    json={
                        "saw_aurora": True,
                        "location": "64.8,-147.7",
                        "intensity": 2,
                    },
                )
            assert resp.status_code == 201
            body = resp.json()
            assert body["saw_aurora"] is True
            assert body["intensity"] == 2
            assert body["lat"] == pytest.approx(64.8)
            assert db.query(Observation).count() == 1
        finally:
            main.app.dependency_overrides.clear()

    def test_a_second_report_for_a_recipient_replaces_unless_it_names_a_place(
        self, db, monkeypatch, admin_auth
    ):
        from fastapi.testclient import TestClient

        import opennight.main as main

        monkeypatch.setattr(main, "init_db", lambda: None)
        monkeypatch.setattr(main, "init_cache", lambda: None)
        monkeypatch.setattr(main.scheduler, "start", lambda: None)
        monkeypatch.setattr(main.scheduler, "shutdown", lambda **_: None)
        main.app.dependency_overrides[get_db] = lambda: db
        sub = _sub(db)
        when = dt.datetime(2026, 1, 15, 6, 0)
        home = _snapshot(db, sub, checked_at=when, alerted=False)
        body = {"recipient": sub.recipient, "observed_at": f"{when.isoformat()}Z"}

        try:
            with TestClient(main.app) as client:
                client.auth = admin_auth
                for saw in (False, True):
                    r = client.post("/report", json=body | {"saw_aurora": saw})
                    assert r.status_code == 201
                (label,) = db.query(Observation).all()
                assert label.saw_aurora is True and label.alert_log_id == home.id

                # Seen somewhere else that night: not an answer about home.
                r = client.post(
                    "/report",
                    json=body | {"saw_aurora": False, "location": "65.0,-147.0"},
                )
                assert r.status_code == 201 and r.json()["lat"] == pytest.approx(65.0)
                # It waits for its own conditions (backfill.link_pending).
                assert r.json()["alert_log_id"] is None
            db.refresh(label)
            assert label.saw_aurora is True and db.query(Observation).count() == 2
        finally:
            main.app.dependency_overrides.clear()
