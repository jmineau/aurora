"""
The check cycle's alert decision.

Threshold, per-subscription cooldown and the per-recipient send cap.  No network:
the checker and the delivery call site are replaced, and scores are set per
location.
"""

import datetime as dt
from types import SimpleNamespace as NS

import pytest

from opennight import channels
from opennight.config import Settings
from opennight.db import AlertLog, Subscription, recipient_for, utcnow

PHONE = "+15551234567"


class FakeResult:
    """The parts of a CheckResult the cycle reads."""

    def __init__(self, score: float):
        self.terrain = NS(elevation_m=1.0, horizon_deg=1.0)
        self.light_pollution = NS(bortle=2.0)
        self.score = NS(visibility_score=score)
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
    ``cycle.sent`` lists the subscription ids alerted.
    """
    from opennight import cycle as cycle_module

    state = NS(scores={}, sent=[], db=memory_db)

    async def _check(lat, lon, **_):
        return FakeResult(state.scores[lat])

    async def _send(sub, d, pick=None):
        state.sent.append(sub.id)
        return channels.Delivery(ok=True, message_id="id")

    def _db():
        yield memory_db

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
