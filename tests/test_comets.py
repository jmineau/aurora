"""
Comets: the orbit against a published ephemeris, what is seen from a place, the feed and the page.

The published positions are JPL Horizons' for C/2023 A3 (Tsuchinshan-ATLAS),
read on 2026-12-30: geocentric astrometric right ascension and declination
(ICRF), the total magnitude, the distances from the sun and the Earth (au) and
the angle from the sun, at 00:00 UT on each day.  The elements are the ones
Horizons computed that from (JPL's Small-Body Database, epoch 2024-May-18),
with its M1 = 8.9 and k1 = 5.5.
"""

import asyncio
import dataclasses
import datetime as dt
import json
import math

import httpx
import numpy as np
import pytest

from opennight.factors import comets as feed
from opennight.factors import light_pollution
from opennight.factors.comets import Comet
from opennight.public import api as public_api
from opennight.public import comets, common, sky
from tests import test_dashboard, test_meteors
from tests.test_dashboard import _run_node

web = test_dashboard.web  # shared fixtures
forecast = test_meteors.forecast
UTC = dt.UTC
A3 = Comet(
    designation="C/2023 A3",
    name="Tsuchinshan-ATLAS",
    e=1.000095368540586,
    q=0.3914300748355564,
    inc=139.112109080566,
    node=21.55947897244586,
    peri=308.4917649633916,
    tp=2460581.240845175775,
    epoch=2460448.5,
    m1=8.9,
    k1=5.5,
)
# Day of October 2024: RA, Dec, T-mag (None where Horizons prints "6."), r, delta, S-O-T.
HORIZONS = {
    14: (219.33487, -0.26901, None, 0.580702386859, 0.47707161281321, 21.5329),
    15: (224.64867, 0.29029, None, 0.599072351683, 0.48614133985676, 25.9497),
    16: (229.67244, 0.80339, None, 0.617695399065, 0.49952146046310, 30.0878),
    17: (234.34887, 1.26296, 6.387, 0.636525919384, 0.51672425471053, 33.8827),
    18: (238.64978, 1.66664, 6.542, 0.655524424878, 0.53724135529520, 37.3027),
    19: (242.57087, 2.01593, 6.703, 0.674656771387, 0.56057942875148, 40.3419),
    20: (246.12494, 2.31482, 6.868, 0.693893460615, 0.58628343783663, 43.0124),
    21: (249.33548, 2.56859, 7.033, 0.713209022742, 0.61394860310062, 45.3375),
}
SLC = (40.8, -111.9)
# 9 PM on 13 October in Salt Lake City: the comet has set for the night.
NOW = dt.datetime(2024, 10, 14, 3, tzinfo=UTC)


def comet(**changes) -> Comet:
    return dataclasses.replace(A3, **changes)


# ── The orbit ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("day", HORIZONS)
def test_position_and_magnitude_against_horizons(day):
    ra, dec, mag, r, delta, from_sun = HORIZONS[day]
    p = comets.position(A3, dt.datetime(2024, 10, day, tzinfo=UTC))
    assert sky.separation(p.ra, p.dec, ra, dec) < 0.02
    assert abs(p.r - r) < 2e-4 and abs(p.delta - delta) < 2e-4
    assert abs(p.elongation - from_sun) < 0.02
    if mag is not None:
        assert abs(p.magnitude - mag) < 0.002


@pytest.mark.parametrize("e", [0.1, 0.9, 0.967, 0.99999])
@pytest.mark.parametrize("days", [-4000.0, -30.0, -0.01, 0.0, 1.0, 200.0, 4000.0])
def test_an_ellipse_solves_keplers_equation(e, days):
    c = comet(e=e)
    a = c.q / (1.0 - e)
    x, y = comets._in_plane(c, days)
    ecc = math.atan2(y / (a * math.sqrt(1.0 - e * e)), x / a + e)
    mean = comets._GAUSS / a**1.5 * days
    turn = 2.0 * math.pi
    assert abs((ecc - e * math.sin(ecc) - mean + math.pi) % turn - math.pi) < 1e-9


def test_a_returning_comet_comes_back_to_its_perihelion():
    halley = comet(e=0.9679359956953211, q=0.5748638313743413)
    period = 2.0 * math.pi * (halley.q / (1.0 - halley.e)) ** 1.5 / comets._GAUSS
    assert 75.0 < period / 365.25 < 77.0
    x, y = comets._in_plane(halley, 3.0 * period)
    assert abs(x - halley.q) < 1e-6 and abs(y) < 1e-4
    far, side = comets._in_plane(halley, 2.5 * period)
    assert abs(far + halley.q * (1.0 + halley.e) / (1.0 - halley.e)) < 1e-6
    assert abs(side) < 1e-4


@pytest.mark.parametrize("days", [-400.0, -50.0, -5.0, 0.0, 5.0, 50.0, 400.0])
def test_a_parabola_lies_between_the_ellipse_and_the_hyperbola(days):
    """The three ways of solving the orbit meet where e is 1."""
    on = comets._in_plane(comet(e=1.0), days)
    for e in (1.0 - 1e-6, 1.0 + 1e-6):
        near = comets._in_plane(comet(e=e), days)
        assert math.hypot(near[0] - on[0], near[1] - on[1]) < 1e-4
    s = on[1] / (2.0 * A3.q)  # Barker's equation, for the tangent of half the anomaly
    w = 3.0 * comets._GAUSS / math.sqrt(2.0) * days / A3.q**1.5
    assert abs(s**3 + 3.0 * s - w) < 1e-9 * max(1.0, abs(w))


def test_the_perihelion_shown_is_the_passage_nearest_to_now():
    encke = comet(e=0.8470857651429065, q=0.339196132360472, tp=2460240.067551879619)
    assert comets._perihelion(encke, dt.datetime(2023, 12, 1, tzinfo=UTC)) == dt.date(
        2023, 10, 22
    )
    # 3.3 years later it is back.
    assert comets._perihelion(encke, dt.datetime(2027, 1, 1, tzinfo=UTC)) == dt.date(
        2027, 2, 10
    )
    assert comets._perihelion(A3, dt.datetime(2040, 1, 1, tzinfo=UTC)) == dt.date(
        2024, 9, 27
    )


# ── Which comets are worth the page ───────────────────────────────────────────


def test_a_hyperbola_far_from_the_sun_is_solved():
    """Barely open orbits long after perihelion: the first step used to overshoot, to an overflow or a wrong place."""
    for e, q, days in ((1.0000006, 0.0055, 35000.0), (1.000002, 0.0125, 4780.0)):
        c = comet(e=e, q=q)
        x, y = comets._in_plane(c, days)
        a = q / (e - 1.0)
        h = math.asinh(y / (a * math.sqrt(e * e - 1.0)))
        assert e * math.sinh(h) - h == pytest.approx(comets._GAUSS / a**1.5 * days)
        assert x == pytest.approx(a * (e - math.cosh(h)))
    assert math.hypot(x, y) == pytest.approx(31.0, abs=0.5)  # au, for the second


def test_bright_means_bright_and_away_from_the_sun():
    at = dt.datetime(2024, 10, 17, tzinfo=UTC)
    assert comets.is_bright(comets.position(A3, at))  # 6.4, 34° from the sun
    assert not comets.is_bright(comets.position(comet(m1=9.6), at))  # 7.1
    # At its perihelion it was 6° from the sun: lost in the daylight, however bright.
    near_sun = comets.position(comet(m1=0.0), dt.datetime(2024, 10, 9, tzinfo=UTC))
    assert near_sun.magnitude < 0.0 and near_sun.elongation < comets.MIN_ELONGATION
    assert not comets.is_bright(near_sun)


def test_the_shortlist_is_the_brightest_first_without_stale_orbits():
    faint = comet(designation="C/2024 F1", m1=12.0)
    brightening = comet(designation="C/2024 B1", m1=10.0, tp=A3.tp + 40.0)
    # A returning comet whose elements are 30 years old: nobody knows where it is.
    old = comet(designation="999P", e=0.6, q=1.0, epoch=A3.epoch - 30 * 365.25, m1=-5.0)
    refit = comet(designation="998P", e=0.6, q=1.0, m1=-5.0)
    short = comets.shortlist([faint, A3, old, brightening, refit], NOW)
    assert [c.designation for c in short] == [
        "998P",
        "C/2023 A3",
        "C/2024 B1",
        "C/2024 F1",
    ]
    # Ranked by the best of the next 30 days, not by today: today it is the fainter.
    now_b1 = comets.position(brightening, NOW).magnitude
    assert now_b1 > comets.position(faint, NOW).magnitude + 1.0
    # A comet whose orbit cannot be worked out is left out, and the others kept.
    odd = comet(designation="odd", e=0.5, q=0.0)
    assert comets.shortlist([odd, A3], NOW) == (A3,)
    many = [comet(designation=f"C/2024 X{i}", m1=10.0 + i) for i in range(40)]
    assert len(comets.shortlist(many, NOW)) == 30


@pytest.fixture
def kept():
    """Put comets in the server's copy, read at a given time."""
    comets.reset_caches()

    def keep(*some, at=NOW):
        comets._kept = comets._Kept(tuple(some), at)

    yield keep
    comets.reset_caches()


def test_the_page_is_for_the_bright_ones_or_else_the_closest(kept):
    at = dt.datetime(2024, 10, 17, tzinfo=UTC)
    assert comets.pick(at) == [] and not comets.any_bright(at)  # nothing read yet
    faint, fainter = comet(designation="F", m1=12.0), comet(designation="G", m1=13.0)
    kept(fainter, faint)
    assert comets.pick(at) == [faint] and not comets.any_bright(at)
    bright = [comet(designation=f"B{i}", m1=5.0 + i / 10) for i in range(4)]
    kept(fainter, *reversed(bright), faint)
    assert comets.pick(at) == bright[:3] and comets.any_bright(at)


def test_the_header_is_answered_once_a_minute(kept, monkeypatch):
    """Every page asks whether a comet is bright: the positions are not worked out each time."""
    at = dt.datetime(2024, 10, 17, tzinfo=UTC)
    kept(A3)
    assert comets.any_bright(at)
    monkeypatch.setattr(comets, "position", lambda c, when: 1 / 0)
    assert comets.any_bright(at + dt.timedelta(seconds=59))
    with pytest.raises(ZeroDivisionError):
        comets.any_bright(at + dt.timedelta(seconds=60))
    monkeypatch.undo()
    kept(comet(m1=12.0))  # a new copy from JPL is asked at once
    assert not comets.any_bright(at + dt.timedelta(seconds=59))


def test_a_copy_is_used_for_thirty_days(kept):
    kept(A3)
    assert comets.kept(NOW + dt.timedelta(days=30)) is not None
    late = NOW + dt.timedelta(days=30, minutes=1)
    assert comets.kept(late) is None and comets.pick(late) == []


# ── From a place ──────────────────────────────────────────────────────────────


def nights(c=A3, place=SLC, now=NOW, bortle=7.0, **kw):
    return comets.report([c], *place, now, bortle, "America/Denver", **kw)[0]


def test_a_comet_low_in_the_west_after_sunset():
    rep = nights()
    assert (rep.designation, rep.name, rep.bright) == (
        "C/2023 A3",
        "Tsuchinshan-ATLAS",
        True,
    )
    assert rep.perihelion == dt.date(2024, 9, 27) and rep.perihelion_distance == 0.39
    assert [n.date for n in rep.nights] == [
        dt.date(2024, 10, 13) + dt.timedelta(days=d) for d in range(5)
    ]
    gone, first, *_ = rep.nights
    # What is left of the night of the 13th has no comet in it.
    assert gone.verdict == "down" and gone.best is None and gone.needed is None
    assert gone.magnitude == 6.0
    # On the 14th: 7:45 PM in Utah, low in the west, twilight not over.
    assert first.best == dt.datetime(2024, 10, 15, 1, 45, tzinfo=UTC)
    assert 10.0 <= first.alt < 15.0 and 255.0 < first.az < 275.0
    assert -18.0 < first.sun_alt <= comets.DARK_SUN_ALT
    assert first.moon_up and 85 < first.moon <= 100 and first.cloud is None
    # A city sky under a bright moon: Bortle 7 takes little more than the moon does.
    assert first.needed < first.needed_dark < 4.5
    assert first.verdict == "binoculars"
    # It climbs out of the twilight night by night while it fades.
    assert [n.alt for n in rep.nights[1:]] == sorted(n.alt for n in rep.nights[1:])
    assert [n.magnitude for n in rep.nights] == sorted(n.magnitude for n in rep.nights)


def test_the_morning_after_starts_with_the_coming_night():
    """At 9 AM the night before is over: it is not listed as a night the comet is not up on."""
    rep = nights(now=dt.datetime(2024, 10, 16, 15, tzinfo=UTC))
    assert [n.date for n in rep.nights] == [
        dt.date(2024, 10, 16) + dt.timedelta(days=d) for d in range(5)
    ]
    assert rep.nights[0].verdict == "binoculars"
    # At 3 AM the night of the 15th is still under way, with no comet left in it.
    before_dawn = nights(now=dt.datetime(2024, 10, 16, 9, tzinfo=UTC)).nights[0]
    assert (before_dawn.date, before_dawn.verdict) == (dt.date(2024, 10, 15), "down")


def test_lower_than_five_degrees_is_not_up():
    """At 8:30 PM on the 13th the comet is still above the horizon, in the haze: the night to look is the next."""
    now = dt.datetime(2024, 10, 14, 2, 30, tzinfo=UTC)
    start = sky.night_start(SLC[1], sky.solar_date(SLC[1], now))
    night, way = comets._night(A3, *SLC, start, now, 7.0, lambda when, alt: None, None)
    assert way and all(p.alt < comets.MIN_ALT for p in way)
    assert night.verdict == "down" and night.best is None
    rep = nights(now=now)
    assert rep.nights[0].verdict == "down" and rep.path[0].time > start + dt.timedelta(
        days=1
    )


def test_the_path_is_the_dark_part_of_the_first_night_it_is_up():
    rep = nights()
    assert len(rep.path) > 3 and all(p.alt >= 0.0 for p in rep.path)
    times = [p.time for p in rep.path]
    assert times == sorted(times) and rep.nights[1].best in times
    assert rep.path[0].alt > rep.path[-1].alt  # setting
    assert all(
        b.time - a.time == dt.timedelta(minutes=15)
        for a, b in zip(rep.path, rep.path[1:], strict=False)
    )


def test_the_verdict_follows_the_brightness():
    by = {m1: nights(comet(m1=m1)).nights[1] for m1 in (3.0, 8.9, 14.0)}
    assert [n.verdict for n in by.values()] == ["eye", "binoculars", "telescope"]
    # The sky is the same; only the comet differs.
    assert len({(n.needed, n.best) for n in by.values()}) == 1
    edge = by[8.9].needed  # as bright as it must be, to the rounding
    assert (
        nights(comet(m1=8.9 + edge - by[8.9].magnitude - 0.06)).nights[1].verdict
        == "eye"
    )
    past = comets.BINOCULAR_MAGNITUDES + 0.06
    assert (
        nights(comet(m1=8.9 + edge - by[8.9].magnitude + past)).nights[1].verdict
        == "telescope"
    )
    within = comets.BINOCULAR_MAGNITUDES - 0.16
    assert (
        nights(comet(m1=8.9 + edge - by[8.9].magnitude + within)).nights[1].verdict
        == "binoculars"
    )


def test_a_darker_sky_and_no_moon_ask_less_of_the_comet():
    city, dark = nights(bortle=8.0).nights[1], nights(bortle=1.0).nights[1]
    assert dark.needed > city.needed and dark.needed == dark.needed_dark
    # Two weeks on, with the comet higher and the moon gone, less is asked still.
    later = nights(now=NOW + dt.timedelta(days=14), bortle=1.0).nights[0]
    assert later.moon_up is False and later.needed > dark.needed + 1.0


def test_lower_in_the_sky_takes_more():
    assert comets._airmass(90.0) == pytest.approx(1.0)
    assert comets._airmass(30.0) == pytest.approx(1.89, abs=0.01)
    assert comets._airmass(5.0) == pytest.approx(4.6, abs=0.1)


def test_the_cloud_of_the_best_hour_is_given():
    asked = {}

    def cloud(when, alt):
        asked[when] = alt
        return 62.4

    rep = nights(cloud=cloud)
    first = rep.nights[1]
    assert rep.nights[0].cloud is None and first.cloud == 62
    # Asked for the way to the comet, not for the sky overhead.
    assert asked[first.best] == pytest.approx(first.alt, abs=0.05)


def test_the_curve_runs_from_a_month_back_to_two_ahead():
    curve = nights().curve
    assert len(curve) == 31 and curve[10].date == NOW.date()
    assert (curve[0].date, curve[-1].date) == (
        dt.date(2024, 9, 14),
        dt.date(2024, 12, 13),
    )
    # Brightest between its perihelion (27 September) and its pass by the Earth (12 October).
    assert min(curve, key=lambda p: p.magnitude).date == dt.date(2024, 10, 8)


def test_never_up_from_the_other_end_of_the_earth():
    """From 80° south in October the sun does not go 6° down: there is no dark sky to look in."""
    rep = nights(place=(-80.0, 0.0))
    assert {n.verdict for n in rep.nights} == {"down"} and rep.path == []


# ── The feed ──────────────────────────────────────────────────────────────────

# As JPL sent it on 2026-12-30 (four of its 4,099 rows, with full-prec=true).
ANSWER = {
    "signature": {"version": "1.0", "source": "NASA/JPL SBDB (Small-Body DataBase) Query API"},
    "fields": ["pdes", "name", "prefix", "e", "q", "i", "om", "w", "tp", "epoch", "M1", "K1"],
    "data": [
        [
            "1P", "Halley", "P", ".9679359956953211", ".5748638313743413", "162.1905300439129",
            "59.09894720612437", "112.2414314637764", "2446469.973616146677", "2439875.5", "5.5", "8.0",
        ],
        [
            "3D", "Biela", "D", "0.751299", "0.879073", "13.2164", "250.669", "221.6588",
            "2390514.115200000000", "2390520.5", "7.1", "10.0",
        ],
        [
            "2023 E1", "ATLAS", "C", ".9469027481696691", "1.026605063116829", "38.31298256859169",
            "164.5742121655385", "105.8946154935637", "2460126.607460658395", "2460127.5", "16.2", "7.",
        ],
        [
            "2023 JN16", "Lemmon", "P", ".1469288330932075", "2.300464755112996", "3.702709006717111",
            "11.8889238438276", "352.9521612151027", "2460674.465459922961", "2460077.5", "16.3", "4.5",
        ],
    ],
    "count": 4099,
}  # fmt: skip


def test_the_answer_is_read_as_jpl_sends_it():
    halley, e1, jn16 = feed._parse(ANSWER)  # Biela is lost: left out
    assert halley == Comet(
        "1P", "Halley", 0.9679359956953211, 0.5748638313743413, 162.1905300439129,
        59.09894720612437, 112.2414314637764, 2446469.973616146677, 2439875.5, 5.5, 8.0,
    )  # fmt: skip
    assert (e1.designation, e1.name, e1.k1) == ("C/2023 E1", "ATLAS", 7.0)
    assert jn16.designation == "P/2023 JN16"


def test_an_answer_without_comets_is_refused():
    """An empty list would take the place of a good copy for a day."""
    with pytest.raises(ValueError, match="no comets"):
        feed._parse(ANSWER | {"data": []})


def test_a_comet_without_a_magnitude_is_left_out():
    row = [
        "2030 A1",
        None,
        "C",
        "1.0",
        "2.0",
        "10",
        "20",
        "30",
        "2462000.5",
        "2462000.5",
    ]
    answer = ANSWER | {
        "data": [[*row, None, "4.0"], [*row, "9.0", None], [*row, "9.0", "4.0"]]
    }
    (only,) = feed._parse(answer)
    assert (only.designation, only.name, only.m1) == ("C/2030 A1", None, 9.0)


def test_other_columns_than_asked_for_are_refused():
    with pytest.raises(ValueError, match="unexpected fields"):
        feed._parse(ANSWER | {"fields": ["pdes", "name"]})


def fetch(handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await feed.fetch_comets(client)

    return asyncio.run(go())


def test_one_request_asks_for_every_comet():
    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json=ANSWER)

    assert len(fetch(handler)) == 3
    (url,) = seen
    assert url.host == "ssd-api.jpl.nasa.gov" and url.path == "/sbdb_query.api"
    assert dict(url.params) == {
        "fields": "pdes,name,prefix,e,q,i,om,w,tp,epoch,M1,K1",
        "sb-kind": "c",
        "full-prec": "true",
    }


def test_a_refusal_is_an_error():
    with pytest.raises(httpx.HTTPStatusError):
        fetch(lambda request: httpx.Response(503))


def test_the_job_asks_once_a_day_and_keeps_its_copy_when_jpl_fails(kept, monkeypatch):
    calls = []

    async def answer(client):
        calls.append(1)
        if len(calls) == 2:
            raise httpx.ConnectError("no route")
        return [A3]

    monkeypatch.setattr(comets, "fetch_comets", answer)
    asyncio.run(comets.refresh_job())
    first = comets._kept
    assert first is not None and first.comets == (A3,)
    asyncio.run(comets.refresh_job())  # the copy is fresh: JPL is not asked
    assert len(calls) == 1 and comets._kept is first
    comets._kept = first._replace(fetched_at=first.fetched_at - dt.timedelta(hours=25))
    stale = comets._kept
    asyncio.run(comets.refresh_job())  # fails: the old copy stays
    assert len(calls) == 2 and comets._kept is stale
    asyncio.run(comets.refresh_job())
    assert len(calls) == 3 and comets._kept.fetched_at > stale.fetched_at


# ── The endpoint and the page ─────────────────────────────────────────────────


class TestEndpoint:
    @pytest.fixture(autouse=True)
    def class_4_sky(self, monkeypatch):
        """The same sky glow whether or not the raster is installed."""
        monkeypatch.setattr(
            light_pollution, "_grid", np.full((1800, 3600), 4.0, dtype=np.float32)
        )

    @pytest.fixture
    def a_comet(self, kept):
        """One comet in the server's copy, at its perihelion a month ago."""
        now = dt.datetime.now(UTC)
        days = (now - dt.datetime(2000, 1, 1, 12, tzinfo=UTC)) / dt.timedelta(days=1)
        kept(comet(tp=2451545.0 + days - 30.0), at=now - dt.timedelta(hours=2))
        return now

    def test_nothing_until_the_orbits_are_read(self, web, forecast):
        assert web.get("/api/public/pages").json()["comets"] is False
        r = web.get("/api/public/comets?lat=40.8&lon=-111.9")
        assert r.status_code == 503 and r.headers["retry-after"] == "600"
        assert "not been read yet" in r.json()["detail"]
        assert forecast == []  # and no weather was asked for

    def test_rounds_caches_and_types(self, web, forecast, a_comet):
        r = web.get("/api/public/comets?lat=40.76&lon=-111.89")
        assert r.status_code == 200 and "max-age=600" in r.headers["cache-control"]
        d = r.json()
        assert (d["lat"], d["lon"]) == (40.8, -111.9)
        assert d["timezone"] == "America/Denver" and d["cloud_forecast"] is True
        assert d["bortle"] == 4.0 and d["bright_magnitude"] == 7.0
        assert dt.datetime.fromisoformat(d["elements_at"]) < a_comet
        (c,) = d["comets"]
        assert c["designation"] == "C/2023 A3" and len(c["nights"]) == 5
        assert len(c["curve"]) == 31
        assert {n["cloud"] for n in c["nights"][:2] if n["best"]} <= {40}
        # The header's link shows exactly when a comet here is bright.
        assert web.get("/api/public/pages").json()["comets"] is c["bright"]
        web.get("/api/public/comets?lat=40.8&lon=-111.9")  # the same 0.1° cell
        assert forecast == [(40.8, -111.9)]

    def test_cloud_is_counted_on_the_way_to_the_comet(self, web, a_comet, monkeypatch):
        """Overcast cirrus hides a third of the light overhead and most of it near the horizon."""
        hour = a_comet.strftime("%Y-%m-%dT%H:00")

        async def cirrus(client, lat, lon):
            return [{"hourly": test_meteors.hourly([hour], high=100)}]

        got = {}

        def report(picked, lat, lon, now, bortle, zone, cloud):
            got["cloud"] = cloud
            return []

        monkeypatch.setattr(public_api.weather, "fetch_forecast", cirrus)
        monkeypatch.setattr(comets, "report", report)
        assert web.get("/api/public/comets?lat=40.8&lon=-111.9").status_code == 200
        cloud = got["cloud"]
        assert cloud(a_comet, 90.0) == pytest.approx(33.0, abs=1.0)
        assert cloud(a_comet, 7.0) == pytest.approx(80.0, abs=3.0)
        assert cloud(a_comet + dt.timedelta(days=5), 7.0) is None

    def test_works_without_a_cloud_forecast(self, web, a_comet, monkeypatch):
        async def boom(client, lat, lon):
            raise RuntimeError("secret upstream detail")

        monkeypatch.setattr(public_api.weather, "fetch_forecast", boom)
        r = web.get("/api/public/comets?lat=40.8&lon=-111.9")
        assert r.status_code == 200 and "secret" not in r.text
        assert "max-age=60" in r.headers["cache-control"]
        d = r.json()
        assert d["cloud_forecast"] is False
        assert all(n["cloud"] is None for n in d["comets"][0]["nights"])

    def test_lookups_are_limited_for_the_whole_server(self, web, forecast, a_comet):
        for i in range(10):
            assert web.get(f"/api/public/comets?lat={i}&lon=0").status_code == 200
        r = web.get("/api/public/comets?lat=20&lon=0")
        assert r.status_code == 429 and "comet lookups" in r.json()["detail"]
        assert web.get("/api/public/comets?lat=3&lon=0").status_code == 200  # kept

    def test_the_page_is_served_like_the_others(self, web):
        r = web.get("/comets")
        assert r.status_code == 200
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
        assert 'href="/comets" aria-current="page">Comets<' in r.text
        assert r.text.index("/static/nav.js") < r.text.index("/static/comets.js")
        nav = web.get("/static/nav.js").text
        # The link shows for a bright comet, and for the admin whatever the comets do.
        assert 'show("comets-link", p && p.comets);' in nav
        assert 'show("comets-link", me && me.is_admin);' in nav


# ── The page's script, run on what the server sends ───────────────────────────

# As much of a browser as comets.js touches.
_BROWSER = """
class E {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.on = {}; this.own = ""; this.hidden = false; }
  set textContent(v) { this.own = String(v); this.children = []; }
  get textContent() { return [this.own, ...this.children.map(c => c.textContent)].join(" ").trim(); }
  appendChild(c) { this.children.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(e, f) { this.on[e] = f; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
const ids = {};
globalThis.document = { getElementById: id => ids[id] ||= new E(id), createElement: t => new E(t),
  createElementNS: (ns, t) => new E(t), createTextNode: t => Object.assign(new E("#text"), { own: t }),
  addEventListener() {} };
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: "#40.8,-111.9" };
globalThis.history = { replaceState() {} };
globalThis.lastPlace = { get: () => null, set() {}, label: () => "Salt Lake City" };
globalThis.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve(ANSWER) });
"""
_SEEN = """
setTimeout(() => {
  const $ = document.getElementById, list = $("comets"), svgs = list.all("svg");
  console.log(JSON.stringify({ message: $("message").textContent, none: $("none").hidden,
    note: $("admin-note").hidden, noneText: $("none-text").textContent, text: list.textContent,
    headings: list.all("h3").map(h => h.textContent), rows: list.all("tr").length,
    pills: list.all("span").filter(s => s.className.startsWith("pill")).map(s => s.textContent),
    labels: svgs.map(s => s.attrs["aria-label"]),
    turned: list.all("g").map(g => g.attrs.transform),
    bad: svgs.flatMap(s => ["line", "circle", "rect", "path", "text"].flatMap(t => s.all(t)))
      .flatMap(n => Object.values(n.attrs)).filter(v => /NaN|undefined|Infinity/.test(v)).length }));
}, 50);
"""


def page(reports, admin=False, zone="America/Denver"):
    answer = {
        "lat": 40.8,
        "lon": -111.9,
        "computed_at": NOW.isoformat(),
        "timezone": zone,
        "bortle": 7.0,
        "cloud_forecast": True,
        "elements_at": NOW.isoformat(),
        "bright_magnitude": comets.BRIGHT_MAGNITUDE,
        "comets": [json.loads(r.model_dump_json()) for r in reports],
    }
    member = "{ is_admin: true, subscriptions: [] }" if admin else "null"
    js = (common.STATIC_DIR / "comets.js").read_text()
    assert js.count("([], opts)") == 3  # the visitor's own way of writing dates
    seen = _run_node(
        "process.env.TZ = 'UTC';"
        f"const ANSWER = {json.dumps(answer)};"
        f"globalThis.navMember = Promise.resolve({member});"
        + _BROWSER
        + js.replace("([], opts)", '("en-US", opts)')
        + _SEEN
    )
    return seen | {"text": " ".join(seen["text"].split())}


def test_the_page_says_when_and_where_to_look():
    seen = page([nights(cloud=lambda when, alt: 20.0)])
    assert seen["message"] == "Showing Salt Lake City." and seen["none"] is True
    assert seen["note"] is True and seen["bad"] == 0
    text = seen["text"]
    assert text.startswith("Comet Tsuchinshan-ATLAS C/2023 A3")
    # Not tonight any more: the first night it can be looked for is named.
    assert "Binoculars needed from your place on Mon, Oct 14." in text
    assert "Look west around 7:45 PM, 13° above the horizon." in text
    assert (
        "It should be magnitude 6.1 (smaller is brighter); a comet there needs 3.7 or brighter"
        in text
    )
    assert seen["headings"] == [
        "Where to look, facing west",
        "The coming nights",
        "How bright it should be",
    ]
    assert seen["rows"] == 6 and seen["pills"] == ["Not up", *["Binoculars"] * 4]
    assert seen["labels"][0].startswith("Look west around 7:45 PM")
    assert seen["labels"][1].startswith("Expected magnitude from Sep 14 to Dec 13: ")
    # The tail points up and to the left, away from a sun below the horizon to the right.
    (turn,) = seen["turned"]
    angle = float(turn.split("rotate(")[1].rstrip(")"))
    assert -180.0 < angle < -90.0
    assert "Closest to the sun on Sep 27, 2024, at 0.39 au." in text
    assert text.endswith("Its orbit was read from NASA on Oct 14, 2024.")


def test_the_page_says_tonight_while_the_comet_is_still_to_come():
    """At 7 PM on the 14th the first night listed is the one to look on."""
    seen = page([nights(now=dt.datetime(2024, 10, 15, 1, tzinfo=UTC))])
    assert "Binoculars needed from your place tonight." in seen["text"]
    assert seen["pills"] == ["Binoculars"] * 5


def test_cloud_takes_the_place_of_the_verdict_in_the_table():
    seen = page([nights(comet(m1=3.0), cloud=lambda when, alt: 85.0)])
    assert "You can see it by eye on Mon, Oct 14." in seen["text"]
    assert "Cloud is forecast then: 85%." in seen["text"]
    assert seen["pills"] == ["Not up", *["Cloudy"] * 4]


def test_with_no_comet_bright_a_visitor_gets_the_short_answer_and_the_admin_the_page():
    faint = nights(comet(m1=12.0))
    assert not faint.bright
    seen = page([faint])
    assert seen["none"] is False and seen["note"] is True and seen["text"] == ""
    assert seen["noneText"] == (
        "The brightest, Comet Tsuchinshan-ATLAS (C/2023 A3), should be about 7 times too faint. "
        "When there is one to look for, this page and the menu will show it."
    )
    admin = page([faint], admin=True)
    assert admin["none"] is False and admin["note"] is False
    assert admin["noneText"] == seen["noneText"]
    assert admin["text"].startswith("Comet Tsuchinshan-ATLAS C/2023 A3")
    assert "Too faint for binoculars from your place" in admin["text"]


@pytest.mark.parametrize(
    ("magnitude", "elongation", "words"),
    [
        (9.9, 60.0, "should be about 14 times too faint"),
        (7.0, 60.0, "should be just too faint"),
        # 6.97, rounded: bright enough, and hidden by the sun.
        (7.0, 8.0, "is too close to the sun in the sky"),
    ],
)
def test_the_short_answer_says_why_no_comet_is_shown(magnitude, elongation, words):
    report = nights(comet(m1=12.0)).model_copy(
        update={"magnitude": magnitude, "elongation": elongation}
    )
    assert f"(C/2023 A3), {words}. " in page([report])["noneText"]


def test_a_bright_comet_near_the_sun_is_not_called_faint():
    report = nights(now=dt.datetime(2024, 10, 9, 1, tzinfo=UTC))
    assert report.magnitude < comets.BRIGHT_MAGNITUDE and not report.bright
    assert "is too close to the sun in the sky. " in page([report])["noneText"]


def test_a_comet_that_is_never_up_has_no_drawing_of_where_to_look():
    seen = page([nights(place=(-80.0, 0.0))], zone=None)
    assert "Not up in a dark sky from your place in the next 5 nights." in seen["text"]
    assert seen["headings"] == ["The coming nights", "How bright it should be"]
    assert seen["pills"] == ["Not up"] * 5 and seen["bad"] == 0
