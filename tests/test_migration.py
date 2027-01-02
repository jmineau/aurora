"""
Schema migration from a pre-channel database.

A pre-channel database (subscriptions.phone NOT NULL) is rebuilt so phone becomes
channel="sms", recipient=<phone>, keeping ids and the alert_log/observations links.
"""

import asyncio

import pytest
import sqlalchemy
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from opennight import db as opennight_db
from opennight.db import Subscription, init_db

_engines = []


def create_engine(url):
    """An engine that _dispose_engines closes after the test."""
    engine = sqlalchemy.create_engine(url)
    _engines.append(engine)
    return engine


@pytest.fixture(autouse=True)
def _dispose_engines():
    yield
    while _engines:
        _engines.pop().dispose()


OLD_SCHEMA = """
CREATE TABLE subscriptions (
    id INTEGER NOT NULL PRIMARY KEY,
    phone VARCHAR NOT NULL,
    address VARCHAR NOT NULL,
    lat FLOAT NOT NULL,
    lon FLOAT NOT NULL,
    threshold FLOAT,
    active BOOLEAN,
    created_at DATETIME,
    last_alerted_at DATETIME,
    elevation_m FLOAT,
    horizon_deg FLOAT,
    bortle FLOAT
);
CREATE INDEX ix_subscriptions_id ON subscriptions (id);
CREATE INDEX ix_subscriptions_phone ON subscriptions (phone);
CREATE TABLE alert_log (
    id INTEGER NOT NULL PRIMARY KEY,
    subscription_id INTEGER REFERENCES subscriptions (id),
    checked_at DATETIME,
    ovation_prob FLOAT, kp_index FLOAT, cloud_cover FLOAT, aod FLOAT,
    elevation_m FLOAT, horizon_deg FLOAT, bortle FLOAT, moon_illumination FLOAT,
    pwv_mm FLOAT, visibility_score FLOAT, alerted BOOLEAN, backfilled BOOLEAN
);
CREATE TABLE observations (
    id INTEGER NOT NULL PRIMARY KEY,
    created_at DATETIME,
    observed_at DATETIME NOT NULL,
    saw_aurora BOOLEAN NOT NULL,
    intensity INTEGER,
    source VARCHAR NOT NULL,
    note VARCHAR,
    phone VARCHAR,
    lat FLOAT,
    lon FLOAT,
    subscription_id INTEGER REFERENCES subscriptions (id),
    alert_log_id INTEGER REFERENCES alert_log (id)
);
INSERT INTO subscriptions (id, phone, address, lat, lon, threshold, active, created_at,
                           last_alerted_at, elevation_m, horizon_deg, bortle)
VALUES (3, '+15551234567', 'N-Utah', 41.7, -111.8, 30.0, 1, '2026-10-01 00:00:00.000000',
        '2026-10-02 06:00:00.000000', 1400.0, 2.0, 4.0),
       (5, '+15557654321', 'Fairbanks', 64.8, -147.7, 50.0, 0, '2026-10-01 00:00:00.000000',
        NULL, NULL, NULL, NULL);
INSERT INTO alert_log (id, subscription_id, checked_at, visibility_score, alerted, backfilled)
VALUES (10, 3, '2026-10-02 06:00:00.000000', 61.0, 1, 0);
INSERT INTO observations (id, observed_at, saw_aurora, source, phone, subscription_id, alert_log_id)
VALUES (20, '2026-10-02 06:30:00.000000', 1, 'sms_reply', '+15551234567', 3, 10);
"""


def _old_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        for stmt in OLD_SCHEMA.split(";"):
            if stmt.strip():
                conn.exec_driver_sql(stmt)
    return engine


def test_migrates_phone_to_sms_recipient(tmp_path):
    engine = _old_db(tmp_path)
    init_db(engine)

    insp = inspect(engine)
    cols = {c["name"]: c for c in insp.get_columns("subscriptions")}
    assert "phone" not in cols
    assert {"channel", "recipient"} <= set(cols)
    assert cols["recipient"]["nullable"] is False
    index_names = {i["name"] for i in insp.get_indexes("subscriptions")}
    assert {"ix_subscriptions_id", "ix_subscriptions_recipient"} <= index_names
    assert "subscriptions_new" not in insp.get_table_names()
    assert "inreach_conversations" in insp.get_table_names()

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, channel, recipient, address, threshold, active, last_alerted_at, bortle "
                "FROM subscriptions ORDER BY id"
            )
        ).all()
        assert rows[0][:6] == (3, "sms", "+15551234567", "N-Utah", 30.0, 1)
        assert rows[0][6].startswith("2026-10-02 06:00") and rows[0][7] == 4.0
        assert rows[1][:6] == (5, "sms", "+15557654321", "Fairbanks", 50.0, 0)
        # Links to the rebuilt table still resolve.
        assert (
            conn.execute(
                text(
                    "SELECT s.recipient FROM alert_log a JOIN subscriptions s ON s.id = a.subscription_id"
                )
            ).scalar_one()
            == "+15551234567"
        )
        assert conn.execute(
            text("SELECT recipient, phone FROM observations WHERE id = 20")
        ).one() == ("+15551234567", "+15551234567")
        # Foreign-key clauses still name "subscriptions", not a temp table.
        fk = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'alert_log'")
        ).scalar_one()
        assert "subscriptions_new" not in fk


def test_migration_is_idempotent_and_orm_works(tmp_path):
    engine = _old_db(tmp_path)
    init_db(engine)
    init_db(engine)  # second run is a no-op

    from sqlalchemy.orm import sessionmaker

    from opennight.db import Subscription

    db = sessionmaker(bind=engine)()
    sub = db.get(Subscription, 3)
    assert sub.channel == "sms" and sub.phone == "+15551234567"
    db.add(
        Subscription(
            channel="inreach",
            recipient="0a1b2c3d-4e5f-6071-8293-a4b5c6d7e8f9",
            address="Algonquin",
            lat=45.8,
            lon=-78.4,
        )
    )
    db.commit()
    added = db.query(Subscription).filter(Subscription.channel == "inreach").one()
    assert added.phone is None and added.id == 6
    db.close()


def test_fresh_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'new.db'}")
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("subscriptions")}
    assert {"channel", "recipient", "recipient_id"} <= cols and "phone" not in cols
    assert "recipients" in inspect(engine).get_table_names()


# ── Reach columns (subscriptions.max_drive_minutes, alert_log.site_id) ──

PRE_REACH_SCHEMA = """
CREATE TABLE subscriptions (
    id INTEGER NOT NULL PRIMARY KEY,
    channel VARCHAR DEFAULT 'sms' NOT NULL,
    recipient VARCHAR NOT NULL,
    address VARCHAR NOT NULL,
    lat FLOAT NOT NULL,
    lon FLOAT NOT NULL,
    threshold FLOAT,
    active BOOLEAN,
    created_at DATETIME,
    last_alerted_at DATETIME,
    elevation_m FLOAT,
    horizon_deg FLOAT,
    bortle FLOAT
);
CREATE INDEX ix_subscriptions_recipient ON subscriptions (recipient);
CREATE TABLE alert_log (
    id INTEGER NOT NULL PRIMARY KEY,
    subscription_id INTEGER REFERENCES subscriptions (id),
    checked_at DATETIME,
    ovation_prob FLOAT, kp_index FLOAT, cloud_cover FLOAT, aod FLOAT,
    elevation_m FLOAT, horizon_deg FLOAT, bortle FLOAT, moon_illumination FLOAT,
    pwv_mm FLOAT, visibility_score FLOAT, alerted BOOLEAN, backfilled BOOLEAN
);
CREATE TABLE observations (
    id INTEGER NOT NULL PRIMARY KEY,
    created_at DATETIME,
    observed_at DATETIME NOT NULL,
    saw_aurora BOOLEAN NOT NULL,
    intensity INTEGER,
    source VARCHAR NOT NULL,
    note VARCHAR,
    phone VARCHAR,
    recipient VARCHAR,
    lat FLOAT,
    lon FLOAT,
    subscription_id INTEGER REFERENCES subscriptions (id),
    alert_log_id INTEGER REFERENCES alert_log (id)
);
INSERT INTO subscriptions (id, channel, recipient, address, lat, lon, threshold, active,
                           last_alerted_at, elevation_m, horizon_deg, bortle)
VALUES (3, 'sms', '+15551234567', 'N-Utah', 41.7, -111.8, 30.0, 1,
        '2026-12-01 06:00:00.000000', 1400.0, 2.0, 4.0),
       (4, 'email', 'friend@example.com', 'Fairbanks', 64.8, -147.7, 50.0, 1, NULL, NULL, NULL, NULL);
INSERT INTO alert_log (id, subscription_id, checked_at, cloud_cover, visibility_score, alerted, backfilled)
VALUES (10, 3, '2026-12-01 06:00:00.000000', 12.0, 61.0, 1, 0);
INSERT INTO observations (id, observed_at, saw_aurora, source, phone, recipient, subscription_id, alert_log_id)
VALUES (20, '2026-12-01 06:30:00.000000', 1, 'sms_reply', '+15551234567', '+15551234567', 3, 10);
"""


def _pre_reach_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pre_reach.db'}")
    with engine.begin() as conn:
        for stmt in PRE_REACH_SCHEMA.split(";"):
            if stmt.strip():
                conn.exec_driver_sql(stmt)
    return engine


def test_reach_columns_are_added_in_place(tmp_path):
    engine = _pre_reach_db(tmp_path)
    init_db(engine)
    init_db(engine)  # idempotent

    insp = inspect(engine)
    assert "max_drive_minutes" in {c["name"] for c in insp.get_columns("subscriptions")}
    assert "site_id" in {c["name"] for c in insp.get_columns("alert_log")}
    assert {"grid_key", "elevation_m", "horizon_deg", "bortle", "name"} <= {
        c["name"] for c in insp.get_columns("reach_sites")
    }

    with engine.connect() as conn:
        # Existing rows are untouched and have reach off.
        assert conn.execute(
            text(
                "SELECT id, channel, recipient, threshold, bortle, max_drive_minutes "
                "FROM subscriptions ORDER BY id"
            )
        ).all() == [
            (3, "sms", "+15551234567", 30.0, 4.0, None),
            (4, "email", "friend@example.com", 50.0, None, None),
        ]
        assert conn.execute(
            text(
                "SELECT id, subscription_id, cloud_cover, visibility_score, alerted, site_id "
                "FROM alert_log"
            )
        ).all() == [(10, 3, 12.0, 61.0, 1, None)]
        assert (
            conn.execute(text("SELECT alert_log_id FROM observations")).scalar_one()
            == 10
        )


def test_reach_rows_work_through_the_orm_after_migration(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import AlertLog, ReachSite, Subscription

    engine = _pre_reach_db(tmp_path)
    init_db(engine)
    db = sessionmaker(bind=engine)()
    sub = db.get(Subscription, 3)
    assert sub.max_drive_minutes is None and db.get(AlertLog, 10).site is None
    sub.max_drive_minutes = 120
    site = ReachSite(
        grid_key="25:189:-380",
        lat=42.49,
        lon=-111.9,
        elevation_m=1500.0,
        horizon_deg=1.0,
        bortle=3.0,
    )
    db.add(AlertLog(subscription_id=3, visibility_score=62.0, alerted=True, site=site))
    db.commit()
    row = db.query(AlertLog).filter(AlertLog.site_id.is_not(None)).one()
    assert row.site.grid_key == "25:189:-380"
    assert db.get(Subscription, 3).max_drive_minutes == 120
    db.close()


def test_observations_gets_the_place_column(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import Observation

    engine = _pre_reach_db(tmp_path)
    assert "place" not in {
        c["name"] for c in inspect(engine).get_columns("observations")
    }
    init_db(engine)
    init_db(engine)  # idempotent

    db = sessionmaker(bind=engine)()
    obs = db.get(Observation, 20)
    # The label that was there is untouched and has no typed place.
    assert (obs.place, obs.alert_log_id, obs.saw_aurora) == (None, 10, True)
    obs.place = "Snowville"
    db.commit()
    assert db.get(Observation, 20).place == "Snowville"
    db.close()


def test_observations_gets_the_photo_column(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import Observation

    engine = _pre_reach_db(tmp_path)
    assert "photo" not in {
        c["name"] for c in inspect(engine).get_columns("observations")
    }
    init_db(engine)
    init_db(engine)  # idempotent
    # Sharing a photo: when it was shared, and the member's agreement and bar.
    for table, columns in (
        ("observations", {"photo_public_at", "clouds"}),
        ("recipients", {"photo_terms_at", "barred_at"}),
    ):
        assert columns <= {c["name"] for c in inspect(engine).get_columns(table)}

    db = sessionmaker(bind=engine)()
    obs = db.get(Observation, 20)
    # The label that was there is untouched and has no photo.
    assert (obs.photo, obs.alert_log_id, obs.saw_aurora) == (None, 10, True)
    obs.photo = "name.jpg"
    db.commit()
    assert db.get(Observation, 20).photo == "name.jpg"
    db.close()


def test_subscriptions_gets_the_removed_column(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import AlertLog

    engine = _pre_reach_db(tmp_path)
    assert "removed_at" not in {
        c["name"] for c in inspect(engine).get_columns("subscriptions")
    }
    init_db(engine)
    init_db(engine)  # idempotent
    db = sessionmaker(bind=engine)()
    subs = db.query(Subscription).all()
    # Every place that was there is still on its member's page.
    assert subs and all(s.removed_at is None for s in subs)
    # And alerts from sightings nearby are off.
    assert all(s.sighting_km is None for s in subs)
    assert all(row.seen_km is None for row in db.query(AlertLog))
    db.close()


def test_alert_log_gets_what_became_of_a_send(tmp_path):
    engine = _pre_reach_db(tmp_path)
    added = {"delivery_status", "delivery_error"}
    assert not added & {c["name"] for c in inspect(engine).get_columns("alert_log")}
    init_db(engine)
    init_db(engine)  # idempotent
    assert added <= {c["name"] for c in inspect(engine).get_columns("alert_log")}
    with engine.connect() as conn:
        # A row from before says nothing about its send, and keeps the rest.
        assert conn.execute(
            text("SELECT id, alerted, delivery_status, delivery_error FROM alert_log")
        ).all() == [(10, 1, None, None)]


def test_notifications_get_their_columns_and_the_device_table(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import PushDevice

    engine = _pre_reach_db(tmp_path)
    assert "push_devices" not in inspect(engine).get_table_names()
    init_db(engine)
    init_db(engine)  # idempotent
    insp = inspect(engine)
    assert {"push_key", "push_shown_at"} <= {
        c["name"] for c in insp.get_columns("alert_log")
    }
    assert {i["name"]: i["column_names"] for i in insp.get_indexes("alert_log")}[
        "ix_alert_log_push_key"
    ] == ["push_key"]
    with engine.connect() as conn:
        # A place that was there notifies a phone once its member has one.
        # And its alerts still go by email.
        assert conn.execute(
            text("SELECT id, notify, email FROM subscriptions WHERE nickname IS NULL")
        ).all() == [(3, 1, 1), (4, 1, 1)]
        assert conn.execute(
            text("SELECT id, push_key, push_shown_at FROM alert_log")
        ).all() == [(10, None, None)]
    db = sessionmaker(bind=engine)()
    sub = db.get(Subscription, 4)
    db.add(
        PushDevice(
            recipient_id=sub.recipient_id, endpoint="https://x", p256dh="p", auth="a"
        )
    )
    # A place added from now on has the switch on too.
    db.add(Subscription(channel="email", recipient="a@b.co", address="x", lat=1, lon=2))
    db.commit()
    assert db.query(PushDevice).one().gone_at is None
    assert all(s.notify and s.email for s in db.query(Subscription))
    db.close()


def test_phone_era_database_also_gets_reach_columns(tmp_path):
    engine = _old_db(tmp_path)
    init_db(engine)
    insp = inspect(engine)
    assert "max_drive_minutes" in {c["name"] for c in insp.get_columns("subscriptions")}
    assert "site_id" in {c["name"] for c in insp.get_columns("alert_log")}


# ── Recipients (recipients table, subscriptions.recipient_id) ──


def _recipient_rows(engine):
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT s.id, r.id, r.channel, r.address, r.manage_token "
                "FROM subscriptions s LEFT JOIN recipients r ON r.id = s.recipient_id "
                "ORDER BY s.id"
            )
        ).all()


def test_each_distinct_recipient_gets_one_row_and_every_subscription_is_linked(
    tmp_path,
):
    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        # A second place for the email recipient, and the same address on another channel.
        conn.exec_driver_sql(
            "INSERT INTO subscriptions (id, channel, recipient, address, lat, lon, threshold, active) "
            "VALUES (5, 'email', 'friend@example.com', 'Nome', 64.5, -165.4, 40.0, 0), "
            "       (6, 'sms', 'friend@example.com', 'Nome', 64.5, -165.4, 40.0, 1)"
        )
    init_db(engine)

    rows = _recipient_rows(engine)
    assert [(r[0], r[2], r[3]) for r in rows] == [
        (3, "sms", "+15551234567"),
        (4, "email", "friend@example.com"),
        (5, "email", "friend@example.com"),
        (6, "sms", "friend@example.com"),
    ]
    by_sub = {r[0]: r[1] for r in rows}
    assert by_sub[4] == by_sub[5] and len(set(by_sub.values())) == 3
    tokens = {r[4] for r in rows}
    assert len(tokens) == 3 and all(len(t) >= 43 for t in tokens)
    assert "ix_subscriptions_recipient_id" in {
        i["name"] for i in inspect(engine).get_indexes("subscriptions")
    }
    with engine.connect() as conn:
        # The string every existing reader uses is untouched.
        assert (
            conn.execute(text("SELECT recipient FROM subscriptions ORDER BY id"))
            .scalars()
            .all()
            == ["+15551234567"] + ["friend@example.com"] * 3
        )

    # A second start changes nothing: same rows, same tokens.
    init_db(engine)
    assert _recipient_rows(engine) == rows


def test_a_subscription_without_a_recipient_is_linked_at_the_next_start(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from opennight.db import Recipient, Subscription

    engine = _pre_reach_db(tmp_path)
    init_db(engine)
    db = sessionmaker(bind=engine)()
    known = db.query(Recipient).filter_by(address="friend@example.com").one()
    assert known.created_at is not None and db.get(Subscription, 4).recipient_id
    known_id = known.id
    for recipient in ("friend@example.com", "new@example.com"):
        db.add(
            Subscription(
                channel="email",
                recipient=recipient,
                address="Nome",
                lat=64.5,
                lon=-165.4,
            )
        )
    db.commit()
    db.close()

    init_db(engine)
    rows = _recipient_rows(engine)
    assert all(r[1] is not None for r in rows)
    assert rows[-2][1] == known_id and rows[-1][3] == "new@example.com"
    assert len({r[1] for r in rows}) == 3


def test_phone_era_database_also_gets_recipients(tmp_path):
    engine = _old_db(tmp_path)
    init_db(engine)
    assert [(r[0], r[2], r[3]) for r in _recipient_rows(engine)] == [
        (3, "sms", "+15551234567"),
        (5, "sms", "+15557654321"),
    ]


# The recipients table before a member could change their email address (#36).
PRE_PENDING_RECIPIENTS = """
CREATE TABLE recipients (
    id INTEGER NOT NULL,
    channel VARCHAR NOT NULL,
    address VARCHAR NOT NULL,
    manage_token VARCHAR NOT NULL,
    created_at DATETIME,
    PRIMARY KEY (id),
    UNIQUE (channel, address),
    UNIQUE (manage_token)
);
INSERT INTO recipients (id, channel, address, manage_token, created_at)
VALUES (7, 'email', 'friend@example.com', 'tok', '2026-12-25 00:00:00.000000')
"""


def test_recipients_gets_the_email_change_columns(tmp_path):
    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        for stmt in PRE_PENDING_RECIPIENTS.split(";"):
            conn.exec_driver_sql(stmt)
    added = {
        "pending_address",
        "pending_token",
        "pending_expires_at",
        "undo_address",
        "undo_token",
        "undo_expires_at",
    }
    assert not added & {c["name"] for c in inspect(engine).get_columns("recipients")}

    for _ in range(2):  # idempotent
        init_db(engine)
        cols = {c["name"]: c for c in inspect(engine).get_columns("recipients")}
        assert added <= set(cols) and all(cols[name]["nullable"] for name in added)
        with engine.connect() as conn:
            # The row is kept, with no change waiting.
            assert (
                conn.execute(
                    text(
                        "SELECT id, address, pending_address, pending_token, "
                        "pending_expires_at, undo_address, undo_token, undo_expires_at "
                        "FROM recipients WHERE id = 7"
                    )
                ).one()
                == (7, "friend@example.com") + (None,) * 6
            )
    # The model can write them.
    from sqlalchemy.orm import sessionmaker

    from opennight.db import Recipient, utcnow

    db = sessionmaker(bind=engine)()
    row = db.get(Recipient, 7)
    row.pending_address, row.pending_expires_at = "new@example.com", utcnow()
    row.undo_address, row.undo_expires_at = "old@example.com", utcnow()
    db.commit()
    db.close()


def test_recipients_gets_the_unsubscribe_token(tmp_path):
    from sqlalchemy.exc import IntegrityError

    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        for stmt in PRE_PENDING_RECIPIENTS.split(";"):
            conn.exec_driver_sql(stmt)
        conn.exec_driver_sql(
            "INSERT INTO recipients (id, channel, address, manage_token) "
            "VALUES (8, 'email', 'other@example.com', 'tok8')"
        )
    for _ in range(2):  # idempotent
        init_db(engine)
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT id, unsubscribe_token FROM recipients WHERE id IN (7, 8)"
            ).all() == [(7, None), (8, None)]
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE recipients SET unsubscribe_token = 'same' WHERE id IN (7, 8)"
        )


def test_recipients_gets_the_sign_in_code_and_every_token_is_replaced_once(tmp_path):
    """The old token was mailed as a link that never expired: those mails must open nothing."""
    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        for stmt in PRE_PENDING_RECIPIENTS.split(";"):
            conn.exec_driver_sql(stmt)
        conn.exec_driver_sql(
            "INSERT INTO recipients (id, channel, address, manage_token) "
            "VALUES (8, 'sms', '+15551234567', 'tok2')"
        )
    added = {"signin_code", "signin_expires_at", "signin_tries"}
    assert not added & {c["name"] for c in inspect(engine).get_columns("recipients")}

    tokens = []
    for _ in range(2):
        init_db(engine)
        cols = {c["name"]: c for c in inspect(engine).get_columns("recipients")}
        assert added <= set(cols) and all(cols[name]["nullable"] for name in added)
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, address, manage_token, signin_code, "
                    "signin_expires_at, signin_tries FROM recipients ORDER BY id"
                )
            ).all()
        assert [row[:2] for row in rows] == [
            (7, "friend@example.com"),
            (8, "+15551234567"),
        ]
        assert all(row[3:] == (None, None, None) for row in rows)
        tokens.append([row[2] for row in rows])
    first, second = tokens
    assert not {"tok", "tok2"} & set(first) and len(set(first)) == 2
    # Only once: a second start leaves the new tokens, and the browsers signed in with them.
    assert first == second


def test_a_token_from_before_the_sign_ins_had_rows_signs_nobody_in(tmp_path):
    """It was stored as it is, so it is in every older copy of the database."""
    engine = _pre_reach_db(tmp_path)
    init_db(engine)
    token = _recipient_tokens(engine)[0]
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE sign_ins")
    init_db(engine)
    with Session(engine) as db:
        assert opennight_db.signed_in(db, token) is None
        new = opennight_db.add_sign_in(db, 1)
        who = opennight_db.signed_in(db, new)
        assert who is not None and who.id == 1


def _recipient_tokens(engine) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT manage_token FROM recipients ORDER BY id")
            ).scalars()
        )


def test_a_failed_sign_in_code_step_changes_nothing_and_runs_again(
    tmp_path, monkeypatch
):
    """Half of it would leave the columns there and the mailed tokens working for good."""
    import opennight.db as db

    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        for stmt in PRE_PENDING_RECIPIENTS.split(";"):
            conn.exec_driver_sql(stmt)
    # Everything but this step, so that only it runs below.
    with monkeypatch.context() as patch:
        patch.setattr(db, "_migrate_sign_in_code", lambda bind: None)
        init_db(engine)
    before = _recipient_tokens(engine)
    assert "tok" in before

    # Fail at the last statement, after every token and two columns are written.
    def fails(conn, cursor, statement, parameters, context, executemany):
        if "ADD COLUMN signin_tries" in statement:
            raise RuntimeError("the power went")

    sqlalchemy.event.listen(engine, "before_cursor_execute", fails)
    with pytest.raises(RuntimeError):
        db._migrate_sign_in_code(engine)
    sqlalchemy.event.remove(engine, "before_cursor_execute", fails)
    cols = {c["name"] for c in inspect(engine).get_columns("recipients")}
    assert not cols & {"signin_code", "signin_expires_at", "signin_tries"}
    assert _recipient_tokens(engine) == before

    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("recipients")}
    assert {"signin_code", "signin_expires_at", "signin_tries"} <= cols
    assert not set(before) & set(_recipient_tokens(engine))


def test_a_failed_statement_is_logged_without_its_values():
    """They can be a member's token or sign-in code."""
    import opennight.db as db

    with (
        pytest.raises(sqlalchemy.exc.OperationalError) as failed,
        db.engine.connect() as conn,
    ):
        conn.execute(text("SELECT :secret FROM no_such_table"), {"secret": "K7P4XM"})
    assert "K7P4XM" not in str(failed.value)


def test_a_half_added_sign_in_code_is_finished_at_the_next_start(tmp_path):
    """The first column there and the rest not: the step is not done."""
    engine = _pre_reach_db(tmp_path)
    with engine.begin() as conn:
        for stmt in PRE_PENDING_RECIPIENTS.split(";"):
            conn.exec_driver_sql(stmt)
        conn.exec_driver_sql("ALTER TABLE recipients ADD COLUMN signin_code VARCHAR")
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("recipients")}
    assert {"signin_code", "signin_expires_at", "signin_tries"} <= cols
    assert "tok" not in _recipient_tokens(engine)


def test_alert_log_gets_its_lookup_index(tmp_path):
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    for engine in (_pre_reach_db(tmp_path), fresh):
        init_db(engine)
        init_db(engine)  # idempotent
        assert {
            i["name"]: i["column_names"]
            for i in inspect(engine).get_indexes("alert_log")
        }["ix_alert_log_subscription_checked"] == ["subscription_id", "checked_at"]


def test_init_db_switches_a_file_database_to_wal(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'wal.db'}")
    init_db(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"


def test_a_request_waits_longer_for_the_write_lock_than_the_event_loop(tmp_path):
    # The hook is on the server's engine; it runs here on a scratch one.
    hook = opennight_db._set_lock_wait
    assert event.contains(opennight_db.engine, "checkout", hook)
    # 40 request threads, up to 32 in the executor and the loop: none waits for another's.
    assert (
        opennight_db.engine.pool.size() + opennight_db.engine.pool._max_overflow >= 73
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'lock.db'}")
    event.listen(engine, "checkout", hook)

    def wait_ms():
        with engine.connect() as conn:
            return conn.exec_driver_sql("PRAGMA busy_timeout").scalar()

    async def on_the_loop():
        return [wait_ms(), await asyncio.to_thread(wait_ms), wait_ms()]

    assert asyncio.run(on_the_loop()) == [5_000, 30_000, 5_000]
