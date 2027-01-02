"""
The check cycle's alert decision.

Threshold, per-subscription cooldown and the per-recipient send cap.  No network:
the checker and the delivery call site are replaced, and scores are set per
location.
"""

import datetime as dt
from types import SimpleNamespace as NS

import pytest

from opennight import channels, lattice, photos
from opennight.config import Settings
from opennight.db import (
    AlertLog,
    Observation,
    Subscription,
    recipient_for,
    utcnow,
)

PHONE = "+15551234567"


class FakeResult:
    """The parts of a CheckResult the cycle reads."""

    def __init__(self, score: float):
        self.terrain = NS(elevation_m=1.0, horizon_deg=1.0)
        self.light_pollution = NS(bortle=2.0)
        self.score = NS(visibility_score=score, f_dark=1.0)
        self.bundle = NS(
            ovation_prob=50.0,
            kp_index=6.0,
            cloud_cover=0.0,
            aod=0.1,
            elevation_m=1.0,
            horizon_deg=1.0,
            bortle=2.0,
            moon_illumination=0.1,
            pwv_mm=5.0,
        )

    def to_dict(self):
        return {"visibility_score": self.score.visibility_score}


@pytest.fixture()
def cycle(memory_db, monkeypatch):
    """
    Run check cycles against memory_db with fake scores, recording sends.

    ``cycle.scores`` maps a subscription's latitude to its score;
    ``cycle.sent`` lists the subscription ids alerted, ``cycle.seen`` how far
    away the sighting behind each was.  ``cycle.sky`` maps a latitude to its
    (darkness, sight-line cloud %).
    """
    from opennight import cycle as cycle_module

    state = NS(scores={}, sent=[], seen=[], sky={}, db=memory_db)

    async def _check(lat, lon, **_):
        result = FakeResult(state.scores[lat])
        result.score.f_dark, result.bundle.cloud_cover = state.sky.get(lat, (1.0, 0.0))
        return result

    async def _send(sub, d, pick=None, seen_km=None, stop_url=None, notify=False):
        state.sent.append(sub.id)
        state.seen.append(seen_km)
        return channels.Delivery(ok=True, message_id="id")

    def _db():
        yield memory_db

    state.send_alert = cycle_module._send_alert  # the real one
    monkeypatch.setattr(cycle_module, "_unscored", 0)
    monkeypatch.setattr(cycle_module.checker, "check", _check)
    monkeypatch.setattr(cycle_module, "_send_alert", _send)
    monkeypatch.setattr(cycle_module, "get_db", _db)
    monkeypatch.setattr(memory_db, "close", lambda: None)

    def _settings(**overrides):
        monkeypatch.setattr(
            cycle_module, "settings", Settings(_env_file=None, **overrides)
        )

    def _add(lat, score, *, recipient=PHONE, channel="sms", threshold=30.0, **kw):
        sub = Subscription(
            channel=channel,
            recipient=recipient,
            address=f"site {lat}",
            lat=lat,
            lon=-111.0,
            threshold=threshold,
            elevation_m=1,
            horizon_deg=1,
            bortle=2,
            **kw,
        )
        memory_db.add(sub)
        memory_db.commit()
        state.scores[lat] = score
        return sub

    state.settings = _settings
    state.add = _add
    state.run = cycle_module.check_all_subscriptions
    _settings()
    return state


def _alerted_ids(db):
    return [
        r.subscription_id for r in db.query(AlertLog).order_by(AlertLog.id) if r.alerted
    ]


async def test_single_subscription_alerts_as_before(cycle):
    sub = cycle.add(40.0, 55.0)
    await cycle.run()
    assert cycle.sent == [sub.id]
    assert sub.last_alerted_at is not None


@pytest.mark.parametrize(
    ("delivery", "alerted", "status", "error"),
    [
        (channels.Delivery(ok=True, message_id="id"), True, "sent", None),
        # Collect-only: nothing left the server, and the snapshot still counts.
        (channels.Delivery(ok=True), True, "collected", None),
        (channels.Delivery(ok=False, error="x" * 500), False, "failed", "x" * 200),
        (channels.Delivery(ok=False), False, "failed", None),
    ],
)
async def test_a_snapshot_says_what_became_of_its_send(
    cycle, monkeypatch, delivery, alerted, status, error
):
    from opennight import cycle as cycle_module

    async def _send(*args, **kw):
        return delivery

    monkeypatch.setattr(cycle_module, "_send_alert", _send)
    cycle.add(40.0, 55.0)
    cycle.add(41.0, 5.0, recipient="+15550000002")  # under its threshold: no attempt
    await cycle.run()
    tried, quiet = cycle.db.query(AlertLog).order_by(AlertLog.id).all()
    assert (tried.alerted, tried.delivery_status, tried.delivery_error) == (
        alerted,
        status,
        error,
    )
    assert (quiet.alerted, quiet.delivery_status, quiet.delivery_error) == (
        False,
        None,
        None,
    )


async def test_the_host_is_told_once_when_the_checks_stop_scoring(cycle, monkeypatch):
    from opennight import cycle as cycle_module

    lines = []
    monkeypatch.setattr(channels, "notify_failure", lines.append)
    sub = cycle.add(40.0, 55.0)

    async def _down(*args, **kw):
        raise RuntimeError("NOAA is down")

    check = cycle_module.checker.check
    monkeypatch.setattr(cycle_module.checker, "check", _down)
    await cycle.run()
    await cycle.run()
    assert lines == []  # two checks are not an outage yet
    await cycle.run()
    await cycle.run()
    (line,) = lines
    assert "3 checks" in line and "\n" not in line
    # Nothing about a subscriber is in a notice that may go to a public topic.
    assert PHONE not in line and sub.address not in line

    monkeypatch.setattr(cycle_module.checker, "check", check)
    await cycle.run()
    await cycle.run()
    assert len(lines) == 2 and "score again" in lines[1]


async def test_a_server_with_no_places_is_not_an_outage(cycle, monkeypatch):
    lines = []
    monkeypatch.setattr(channels, "notify_failure", lines.append)
    for _ in range(4):
        await cycle.run()
    assert lines == []


async def test_stored_bortle_follows_the_raster(cycle):
    sub = cycle.add(40.0, 10.0)
    sub.bortle = 7.0  # stored from an older raster
    cycle.db.commit()
    await cycle.run()
    assert sub.bortle == 2.0  # what the check read


async def test_only_best_scoring_location_is_alerted(cycle):
    low = cycle.add(40.0, 45.0)
    best = cycle.add(41.0, 80.0)
    mid = cycle.add(42.0, 60.0)
    await cycle.run()

    assert cycle.sent == [best.id]
    # Every subscription still logs its snapshot; only the sent one is "alerted".
    assert cycle.db.query(AlertLog).count() == 3
    assert _alerted_ids(cycle.db) == [best.id]
    # The held-back subscriptions are not put on cooldown.
    assert low.last_alerted_at is None and mid.last_alerted_at is None


async def test_gap_blocks_other_locations_in_later_cycles(cycle):
    a = cycle.add(40.0, 80.0)
    b = cycle.add(41.0, 60.0)
    await cycle.run()
    await (
        cycle.run()
    )  # b still qualifies and is off cooldown, but the recipient was just alerted
    assert cycle.sent == [a.id]

    # Once the recipient gap has passed, b alerts (a is still on its own cooldown).
    cycle.settings(recipient_alert_gap_hours=1.0)
    a.last_alerted_at = utcnow() - dt.timedelta(hours=2)
    cycle.db.commit()
    await cycle.run()
    assert cycle.sent == [a.id, b.id]


async def test_a_removed_place_gets_no_alert_even_switched_on(cycle):
    """Removing a place switches it off; a row switched on by hand stays out."""
    gone = cycle.add(40.0, 80.0)
    gone.removed_at = utcnow()
    kept = cycle.add(41.0, 60.0, recipient="+15550009999")
    cycle.db.commit()
    await cycle.run()
    assert cycle.sent == [kept.id]
    # Nothing was logged for it either.
    assert cycle.db.query(AlertLog).filter_by(subscription_id=gone.id).count() == 0


async def test_a_closed_account_gets_no_alert_even_with_a_subscription_on(cycle):
    # Switched back on by a START reply, or added again through the API.
    closed = recipient_for(cycle.db, "sms", PHONE)
    closed.barred_at = utcnow()
    cycle.add(40.0, 80.0, recipient_id=closed.id)
    other = recipient_for(cycle.db, "sms", "+15550009999")
    kept = cycle.add(41.0, 60.0, recipient="+15550009999", recipient_id=other.id)
    await cycle.run()
    assert cycle.sent == [kept.id]
    # Allowed again, it is checked like anyone.
    closed.barred_at = None
    cycle.db.commit()
    await cycle.run()
    assert len(cycle.sent) == 2


async def test_gap_counts_inactive_subscriptions(cycle):
    old = cycle.add(
        40.0, 80.0, active=False, last_alerted_at=utcnow() - dt.timedelta(hours=1)
    )
    cycle.add(41.0, 60.0)
    await cycle.run()
    assert cycle.sent == [] and old.active is False


async def test_best_is_chosen_among_those_passing_their_own_threshold(cycle):
    cycle.add(40.0, 70.0, threshold=90.0)  # highest score, but below its threshold
    ok = cycle.add(41.0, 50.0, threshold=30.0)
    await cycle.run()
    assert cycle.sent == [ok.id]


async def test_subscription_on_cooldown_does_not_win(cycle):
    cycle.settings(recipient_alert_gap_hours=1.0)
    cycle.add(
        40.0, 90.0, last_alerted_at=utcnow() - dt.timedelta(hours=2)
    )  # 6 h cooldown
    other = cycle.add(41.0, 50.0)
    await cycle.run()
    assert cycle.sent == [other.id]


async def test_cap_is_per_recipient_and_channel(cycle):
    a = cycle.add(40.0, 80.0)
    b = cycle.add(41.0, 60.0, recipient="+15557654321")
    c = cycle.add(42.0, 50.0, recipient="friend@example.com", channel="email")
    await cycle.run()
    assert sorted(cycle.sent) == [a.id, b.id, c.id]


async def test_tie_goes_to_the_older_subscription(cycle):
    first = cycle.add(40.0, 60.0)
    cycle.add(41.0, 60.0)
    await cycle.run()
    assert cycle.sent == [first.id]


async def test_zero_gap_still_sends_one_per_cycle(cycle):
    cycle.settings(recipient_alert_gap_hours=0)
    a = cycle.add(40.0, 80.0)
    b = cycle.add(41.0, 60.0)
    await cycle.run()
    await cycle.run()  # a is on its own cooldown now; nothing holds b back
    assert cycle.sent == [a.id, b.id]


async def test_one_failing_subscription_does_not_stop_the_cycle(cycle):
    cycle.add(40.0, 80.0, recipient="+15557654321")
    ok = cycle.add(41.0, 60.0)
    del cycle.scores[40.0]  # the fake checker raises KeyError for this site
    await cycle.run()
    assert cycle.sent == [ok.id]


@pytest.mark.parametrize("write", ["UPDATE subscriptions", "INSERT INTO alert_log"])
async def test_one_failing_write_does_not_stop_the_cycle(cycle, locked, write):
    first = cycle.add(40.0, 80.0, recipient="+15557654321")
    first.bortle = 7.0  # so that the first pass has something to write
    cycle.db.commit()
    ok = cycle.add(41.0, 60.0)
    locked(write)
    await cycle.run()
    assert cycle.sent[-1] == ok.id
    assert _alerted_ids(cycle.db) == [ok.id]


async def test_an_alert_whose_snapshot_cannot_be_saved_is_not_sent_again(cycle, locked):
    sub = cycle.add(40.0, 80.0)
    locked("INSERT INTO alert_log")
    await cycle.run()
    assert cycle.sent == [sub.id] and _alerted_ids(cycle.db) == []
    await cycle.run()  # the database is free again
    assert cycle.sent == [sub.id]
    assert sub.last_alerted_at is not None


async def test_an_alert_whose_cooldown_cannot_be_saved_is_not_sent(cycle, locked):
    sub = cycle.add(40.0, 80.0)
    locked("UPDATE subscriptions")
    await cycle.run()
    assert cycle.sent == [] and sub.last_alerted_at is None
    await cycle.run()
    assert cycle.sent == [sub.id]


async def test_an_alert_cut_off_by_a_restart_is_not_sent_again(cycle, monkeypatch):
    import asyncio

    from opennight import cycle as cycle_module

    sub = cycle.add(40.0, 80.0)
    send = cycle_module._send_alert

    async def _stopped(sub, *args, **kw):
        await send(sub, *args, **kw)  # the message leaves
        raise asyncio.CancelledError  # and the job is cancelled before it answers

    monkeypatch.setattr(cycle_module, "_send_alert", _stopped)
    with pytest.raises(asyncio.CancelledError):
        await cycle.run()
    cycle.db.rollback()  # what closing the session does
    monkeypatch.setattr(cycle_module, "_send_alert", send)
    await cycle.run()
    assert cycle.sent == [sub.id]


async def test_reply_links_to_the_snapshot_of_the_alert_sent(cycle):
    """Three locations qualify; the cap sends one; the Y reply labels that one."""
    from opennight.observations import record_observation

    cycle.add(40.0, 45.0)
    best = cycle.add(41.0, 80.0)
    cycle.add(42.0, 60.0)
    await cycle.run()

    obs = record_observation(
        cycle.db, saw_aurora=True, recipient=PHONE, source="sms_reply", link="reply"
    )
    assert obs.subscription_id == best.id
    assert obs.alert_log.alerted is True and obs.alert_log.visibility_score == 80.0


def test_check_job_runs_at_start_and_runs_late_rather_than_never(
    memory_db, monkeypatch
):
    # APScheduler's default misfire_grace_time is 1 s: a run that starts later is
    # skipped (seen in the live log), and an interval job first fires one
    # interval after start.
    from fastapi.testclient import TestClient

    import opennight.main as main

    jobs = {}
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "init_cache", lambda: None)
    monkeypatch.setattr(main.scheduler, "start", lambda: None)
    monkeypatch.setattr(main.scheduler, "shutdown", lambda **_: None)
    monkeypatch.setattr(
        main.scheduler, "add_job", lambda func, *a, **kw: jobs.setdefault(kw["id"], kw)
    )
    before = dt.datetime.now(dt.UTC)
    with TestClient(main.app):
        pass

    job = jobs["aurora_check"]
    assert job["misfire_grace_time"] is None
    assert job["coalesce"] is True
    assert before <= job["next_run_time"] <= dt.datetime.now(dt.UTC)
    # Once a day, by day: reports that wait for their conditions.
    assert jobs["link_pending"]["hour"] == 12
    # NOAA empties its power file at 00 UTC, whatever this machine's zone is.
    wind = jobs["solar_wind"]
    assert (wind["hour"], wind["minute"], wind["timezone"]) == (23, "53,58", "UTC")
    # A minute late is still that day's run.
    assert jobs["link_pending"]["misfire_grace_time"] is None


def test_startup_says_that_a_calibration_is_in_use(api, monkeypatch, caplog):
    # The checker is created on import, before logging is set up: a line logged
    # there never reaches the journal.
    from fastapi.testclient import TestClient

    import opennight.main as main
    from opennight.calibration.model import Calibration

    cal = Calibration(0.0, {}, {}, l2=1.0, n_samples=40, n_positive=12)
    monkeypatch.setattr(main.app.state.checker, "calibration", cal)
    with TestClient(main.app):
        pass
    assert "Loaded calibration (n=40, positives=12)" in caplog.text


# ── Sightings nearby ──────────────────────────────────────────────────────────

THEM = "+15550001111"


def _sighting(cycle, lat=41.0, *, minutes_ago=10, **kw):
    """Someone 1 degree (111 km) from latitude 40 says what they saw."""
    values = {
        "observed_at": utcnow() - dt.timedelta(minutes=minutes_ago),
        "saw_aurora": True,
        "source": "member_page",
        "recipient": THEM,
        "lat": lat,
        "lon": -111.0,
    } | kw
    cycle.db.add(Observation(**values))
    cycle.db.commit()


async def test_a_sighting_nearby_alerts_below_the_threshold(cycle):
    near = cycle.add(40.0, 5.0, sighting_km=200)
    cycle.add(40.1, 5.0, recipient="+1555000222", sighting_km=50)  # too far for them
    cycle.add(40.2, 5.0, recipient="+1555000333")  # never asked for it
    _sighting(cycle)
    await cycle.run()
    assert cycle.sent == [near.id]
    # The place is known to about 50 km only.
    blurred = lattice.haversine_km(40.0, -111.0, *photos.blur(41.0, -111.0))
    assert cycle.seen == [blurred] and abs(blurred - 111.2) > 1
    assert [r.seen_km for r in cycle.db.query(AlertLog) if r.alerted] == [blurred]
    # A Y/N reply finds this place's snapshot, and the cooldown runs.
    assert _alerted_ids(cycle.db) == [near.id]
    await cycle.run()
    assert cycle.sent == [near.id]


async def test_a_sighting_at_one_of_their_places_has_that_place(cycle):
    theirs = cycle.add(41.0, 5.0, recipient=THEM)
    near = cycle.add(40.0, 5.0, sighting_km=200)
    _sighting(cycle, lat=None, lon=None, subscription_id=theirs.id)
    await cycle.run()
    assert cycle.sent == [near.id]


@pytest.mark.parametrize(
    "sighting",
    [
        {"saw_aurora": False},
        {"minutes_ago": 90},
        {"recipient": PHONE},  # their own
        {"recipient": None},
        {"source": "report_api"},  # the JSON API can be open to anyone
        {"source": "backfill"},
        {"lat": None, "lon": None},
    ],
)
async def test_what_is_no_news_of_a_sighting(cycle, sighting):
    cycle.add(40.0, 5.0, sighting_km=500)
    _sighting(cycle, **sighting)
    await cycle.run()
    assert cycle.sent == []


async def test_who_saw_it_is_not_told_that_someone_else_did(cycle):
    # Two members 111 km apart report it on the member page: neither needs the news.
    cycle.add(40.0, 5.0, sighting_km=300)
    cycle.add(41.0, 5.0, recipient=THEM, sighting_km=300)
    other = cycle.add(40.5, 5.0, recipient="+1555000222", sighting_km=300)
    _sighting(cycle, lat=40.0, recipient=PHONE)
    _sighting(cycle)
    await cycle.run()
    assert cycle.sent == [other.id]


@pytest.mark.parametrize("sky", [(0.0, 0.0), (0.3, 0.0), (1.0, 95.0)])
async def test_a_sighting_does_not_overrule_twilight_or_overcast(cycle, sky):
    cycle.add(40.0, 5.0, sighting_km=500)
    cycle.sky[40.0] = sky
    _sighting(cycle)
    await cycle.run()
    assert cycle.sent == []


async def test_a_closed_accounts_sighting_alerts_nobody(cycle):
    recipient_for(cycle.db, "sms", THEM).barred_at = utcnow()
    cycle.add(40.0, 5.0, sighting_km=500)
    _sighting(cycle)
    await cycle.run()
    assert cycle.sent == []


async def test_an_ordinary_alert_does_not_mention_a_sighting(cycle):
    cycle.add(40.0, 60.0, sighting_km=500)
    _sighting(cycle)
    await cycle.run()
    assert cycle.seen == [None]


@pytest.mark.parametrize(
    "source", ["sms_reply", "email_reply", "inreach_reply", "push_reply"]
)
@pytest.mark.parametrize(("alert_minutes_ago", "told"), [(40, True), (600, False)])
async def test_a_reply_counts_only_for_a_fresh_alert(
    cycle, source, alert_minutes_ago, told
):
    theirs = cycle.add(41.0, 5.0, recipient=THEM)
    near = cycle.add(40.0, 5.0, sighting_km=200)
    alert = AlertLog(
        subscription_id=theirs.id,
        alerted=True,
        checked_at=utcnow() - dt.timedelta(minutes=alert_minutes_ago),
    )
    cycle.db.add(alert)
    cycle.db.commit()
    _sighting(
        cycle,
        lat=None,
        lon=None,
        source=source,
        subscription_id=theirs.id,
        alert_log_id=alert.id,
    )
    await cycle.run()
    assert cycle.sent == ([near.id] if told else [])


async def test_the_alert_says_how_far_away_it_was_seen(cycle, monkeypatch):
    sub, bodies = cycle.add(40.0, 5.0), []
    monkeypatch.setattr(
        channels,
        "deliver",
        lambda *a: bodies.append(a[3]) or channels.Delivery(ok=True, message_id="id"),
    )
    await cycle.send_alert(sub, {"visibility_score": 5.0}, None, 111.0)
    assert "seen about 100 km away in the last hour, score 5/100" in bodies[0]


async def test_only_an_email_alert_gets_the_link_that_stops_it(cycle, monkeypatch):
    from opennight import cycle as cycle_module
    from opennight.db import Recipient, recipient_for

    monkeypatch.setattr(cycle_module, "_send_alert", cycle.send_alert)
    sent = {}

    def _deliver(channel, recipient, subject, body, stop_url):
        # Saved before the send: nothing is left for a rollback to undo.
        cycle.db.rollback()
        sent[channel] = (body, stop_url)
        return channels.Delivery(ok=True, message_id="id")

    monkeypatch.setattr(channels, "deliver", _deliver)
    for lat, channel, address in (
        (40.0, "email", "a@example.com"),
        (41.0, "sms", PHONE),
    ):
        who = recipient_for(cycle.db, channel, address)
        cycle.add(lat, 80.0, channel=channel, recipient=address, recipient_id=who.id)

    async def alert():
        cycle.db.query(Subscription).update({Subscription.last_alerted_at: None})
        cycle.db.commit()
        await cycle.run()
        return sent["email"][1]

    assert await alert() is None  # no member page to link to
    assert cycle.db.query(Recipient.unsubscribe_token).all() == [(None,), (None,)]

    cycle.settings(public_base_url="https://aurora.example.net")
    first = await alert()
    who = cycle.db.query(Recipient).filter_by(channel="email").one()
    assert first == (
        f"https://aurora.example.net/api/member/unsubscribe/{who.unsubscribe_token}"
    )
    assert len(who.unsubscribe_token) == 43
    assert who.unsubscribe_token != who.manage_token
    assert await alert() == first  # the link in an older mail goes on working
    # An SMS gets none, and both texts still end with the question.
    assert sent["sms"][1] is None
    assert all(body.endswith("Reply Y or N") for body, _ in sent.values())


# ── Notifications from the site: the phones first, then the email ────────────


@pytest.fixture()
def member_place(cycle, monkeypatch):
    """
    An email member's place over its threshold, with the real ``_send_alert``.

    ``deliveries`` maps a channel to what its send answers; ``sent`` lists
    (channel, recipient, subject, body) in the order they went, and
    ``noticed`` the channels whose failure the host would be told of.
    """
    from opennight import cycle as cycle_module
    from opennight.db import PushDevice

    monkeypatch.setattr(cycle_module, "_send_alert", cycle.send_alert)
    monkeypatch.setattr(cycle_module.settings, "vapid_private_key", "a-private-key")
    who = recipient_for(cycle.db, "email", "ada@example.com")
    sub = cycle.add(
        40.0, 80.0, channel="email", recipient=who.address, recipient_id=who.id
    )
    device = PushDevice(
        recipient_id=who.id,
        endpoint="https://fcm.googleapis.com/x",
        p256dh="p",
        auth="a",
    )
    cycle.db.add(device)
    cycle.db.commit()
    state = NS(
        sub=sub,
        device=device,
        sent=[],
        noticed=[],
        deliveries={
            "push": channels.Delivery(ok=True, message_id="one-time-key"),
            "email": channels.Delivery(ok=True, message_id="<mail-id>"),
        },
    )

    def _deliver(channel, recipient, subject, body, stop_url=None, *, notice=True):
        cycle.db.rollback()  # saved before the send
        state.sent.append((channel, recipient, subject, body))
        if notice and not state.deliveries[channel].ok:
            state.noticed.append(channel)
        return state.deliveries[channel]

    monkeypatch.setattr(channels, "deliver", _deliver)
    return state


async def test_a_member_with_a_phone_gets_the_email_and_then_the_notification(
    cycle, member_place
):
    await cycle.run()
    # The notification last: its key is stored right after it, so a phone that
    # shows or answers it never gets there while the mail is still on its way.
    mail, push = member_place.sent
    assert push == (
        "push",
        "ada@example.com",
        "Aurora alert",
        "site 40.0: score 80/100. Saw it? Answer yes or no.",
    )
    assert mail[:3] == ("email", "ada@example.com", "Aurora alert")
    assert mail[3] == (
        "OpenNight aurora alert, site 40.0: score 80/100. Saw it? Reply Y or N"
    )
    (row,) = cycle.db.query(AlertLog).all()
    assert (row.alerted, row.delivery_status, row.delivery_error) == (
        True,
        "sent",
        None,
    )
    # The key the notification carried answers this snapshot.
    assert (row.push_key, row.push_shown_at) == ("one-time-key", None)
    # One alert, one cooldown: the next check sends neither again.
    await cycle.run()
    assert len(member_place.sent) == 2


@pytest.mark.parametrize(
    ("push", "mail", "alerted", "status", "error", "key", "noticed"),
    [
        # The phone got it and the mail host was down.
        (
            channels.Delivery(ok=True, message_id="k"),
            channels.Delivery(ok=False, error="SMTP down"),
            True,
            "sent",
            "email: SMTP down",
            "k",
            ["email"],
        ),
        # The phone's address is dead, and the email went: the alert went, so
        # the host is told of no failure.
        (
            channels.Delivery(ok=False, error="HTTP 410"),
            channels.Delivery(ok=True, message_id="<id>"),
            True,
            "sent",
            "notification: HTTP 410",
            None,
            [],
        ),
        (
            channels.Delivery(ok=False, error="HTTP 410"),
            channels.Delivery(ok=False),
            False,
            "failed",
            "notification: HTTP 410; email: failed",
            None,
            ["email", "push"],
        ),
        # No mail host on this server: the mail is only logged.
        (
            channels.Delivery(ok=True, message_id="k"),
            channels.Delivery(ok=True),
            True,
            "sent",
            None,
            "k",
            [],
        ),
    ],
)
async def test_the_alert_is_sent_if_either_went_and_the_record_names_the_one_that_did_not(
    cycle, member_place, push, mail, alerted, status, error, key, noticed
):
    member_place.deliveries.update(push=push, email=mail)
    await cycle.run()
    assert [s[0] for s in member_place.sent] == ["email", "push"]
    assert member_place.noticed == noticed
    (row,) = cycle.db.query(AlertLog).all()
    assert (row.alerted, row.delivery_status, row.delivery_error, row.push_key) == (
        alerted,
        status,
        error,
        key,
    )
    # The cooldown starts on every attempt, as for any channel.
    assert member_place.sub.last_alerted_at is not None


@pytest.mark.parametrize(
    "why", ["switch off", "device gone", "no device", "no keys", "a text"]
)
async def test_only_the_email_goes_where_no_phone_is_to_be_notified(
    cycle, member_place, why, monkeypatch
):
    if why == "no keys":
        # The host took the keys out after this member turned notifications on.
        from opennight import cycle as cycle_module

        monkeypatch.setattr(cycle_module.settings, "vapid_private_key", "")
    elif why == "switch off":
        member_place.sub.notify = False
    elif why == "device gone":
        member_place.device.gone_at = utcnow()
    elif why == "no device":
        cycle.db.delete(member_place.device)
    else:
        # A phone number has no member page to turn notifications on from.
        member_place.sub.channel, member_place.sub.recipient = "sms", PHONE
        member_place.deliveries["sms"] = channels.Delivery(ok=True, message_id="SM1")
    cycle.db.commit()
    await cycle.run()
    (only,) = member_place.sent
    assert only[0] == ("sms" if why == "a text" else "email")
    assert cycle.db.query(AlertLog).one().push_key is None


@pytest.mark.parametrize("phone", ["takes it", "does not", "is gone"])
async def test_a_place_with_email_off_mails_only_when_no_phone_took_the_alert(
    cycle, member_place, phone
):
    member_place.sub.email = False
    if phone == "does not":
        member_place.deliveries["push"] = channels.Delivery(ok=False, error="HTTP 410")
    elif phone == "is gone":
        member_place.device.gone_at = utcnow()
    cycle.db.commit()
    await cycle.run()
    (row,) = cycle.db.query(AlertLog).all()
    assert (row.alerted, row.delivery_status) == (True, "sent")
    # The notification carries its own words, whichever way it goes.
    assert all("Reply Y or N" not in s[3] for s in member_place.sent if s[0] == "push")
    assert ([s[0] for s in member_place.sent], row.push_key, row.delivery_error) == {
        "takes it": (["push"], "one-time-key", None),
        "does not": (["push", "email"], None, "notification: HTTP 410"),
        "is gone": (["email"], None, None),
    }[phone]
    # The alert went, so the host is told of no failure.
    assert member_place.noticed == []


@pytest.mark.parametrize(
    "nickname,named", [("The cabin", "The cabin"), ("🌲", "site"), (None, "site")]
)
async def test_an_alert_names_the_place_by_its_nickname(
    cycle, member_place, nickname, named
):
    member_place.sub.address, member_place.sub.nickname = "site", nickname
    cycle.db.commit()
    await cycle.run()
    texts = [s[3] for s in member_place.sent]
    assert texts and all(named in t for t in texts)


async def test_the_check_cycle_names_no_place(cycle, caplog):
    cycle.add(40.0, 80.0)
    cycle.add(41.0, 10.0)
    del cycle.scores[41.0]  # its check fails
    with caplog.at_level("INFO"):
        await cycle.run()
    assert "sub=1  score=80.0" in caplog.text
    assert "Error processing subscription id=2" in caplog.text
    assert "site 4" not in caplog.text
