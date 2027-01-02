"""
The compact alert sent on every channel.

At most 160 characters, GSM-7 basic and ASCII only (one SMS segment, one inReach
message), Y/N prompt always kept.
"""

import pytest

from opennight import messages

D = {
    "lat": 41.7,
    "lon": -111.8,
    "visibility_score": 72.4,
    "calibrated": True,
    "ovation_probability": 40.0,
    "aurora_elevation_deg": 14.6,
    "kp_index": 6.33,
    "cloud_cover_pct": 30.0,
    "cloud_poleward_pct": 4.0,
    "aod_550nm": 0.12,
    "pwv_mm": 8.0,
    "moon_illumination": 0.42,
    "moon_altitude_deg": -5.0,
    "bortle": 4.0,
    "horizon_deg": 2.1,
    "forecast_time": "2026-11-06T08:40:00+00:00",
    "checked_at": "2026-11-06T08:10:00+00:00",
}


def _ok(text: str) -> None:
    assert len(text) <= messages.MAX_CHARS
    assert text.isascii()
    bad = {c for c in text if c not in messages.GSM7_BASIC}
    assert not bad, f"non-GSM-7 characters force UCS-2: {bad}"
    assert text.endswith(messages.REPLY_PROMPT)


def test_example_line():
    text = messages.format_alert("N Utah", D, "America/Denver")
    assert text == (
        "OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. "
        "01:10-01:40 MST. Saw it? Reply Y or N"
    )
    _ok(text)


def test_uncalibrated_moon_up_utc_fallback():
    d = {**D, "calibrated": False, "moon_altitude_deg": 20.0}
    text = messages.format_alert("N Utah", d, None)
    assert text == (
        "OpenNight aurora alert, N Utah: score 72/100. Kp 6.3, cloud 30%, moon 42%. "
        "08:10-08:40Z. Saw it? Reply Y or N"
    )
    _ok(text)


def test_a_sighting_nearby_is_said_roughly():
    text = messages.format_alert("N Utah", D, "America/Denver", 118.0)
    assert text == (
        "OpenNight aurora alert, N Utah: seen about 100 km away in the last hour, "
        "72% chance. Kp 6.3, cloud 30%. 01:10-01:40 MST. "
        "Saw it? Reply Y or N"
    )
    _ok(text)
    assert "Salt Lake City, UT: seen" in messages.format_alert(
        "Salt Lake City, UT", D, "America/Denver", 118.0
    )
    # Never nearer than the place is known.
    assert "about 50 km away" in messages.format_alert("x", D, None, 3.0)
    _ok(messages.format_alert("A very long place name, " * 5, D, None, 480.0))


def test_detailed_factors_not_sent():
    text = messages.format_alert("N Utah", D, "America/Denver")
    for absent in ("AOD", "PWV", "Bortle", "orizon", "toward"):
        assert absent not in text


def test_unknown_timezone_and_stale_forecast():
    d = {**D, "forecast_time": "2026-11-06T08:00:00+00:00"}
    assert " 08:10Z. " in messages.format_alert("x", d, "Not/AZone")


def test_long_unicode_place_is_cut_first_prompt_kept():
    place = (
        "Parc national de la Jacques-Cartier, Québec — « réserve faunique » [north] "
        * 4
    )
    text = messages.format_alert(place, D, "America/Toronto")
    _ok(text)
    assert text.startswith(
        "OpenNight aurora alert, Parc national de la Jacques-Cartier, Quebec"
    )
    # Every detail survives; only the place was shortened.
    for piece in ("72% chance", "Kp 6.3", "cloud 30%", "moon 42% down", "EST"):
        assert piece in text


@pytest.mark.parametrize(
    "missing", ["kp_index", "cloud_cover_pct", "moon_illumination", "checked_at"]
)
def test_missing_fields_are_skipped(missing):
    d = {k: v for k, v in D.items() if k != missing}
    _ok(messages.format_alert("x", d, "America/Denver"))


@pytest.mark.parametrize("n", [0, 50, 159, 160, 161, 1000])
def test_hard_cap(n):
    assert len(messages.to_compact_text("é" * n)) <= 160


def test_to_compact_text():
    out = messages.to_compact_text(
        "Kp 6 — at 15°\n“bright” 🌌 Montréal… {x} [y] ~|^`\\"
    )
    assert out == 'Kp 6 - at 15deg "bright" Montreal... x y'
    assert all(c in messages.GSM7_BASIC for c in out)


@pytest.mark.parametrize(
    ("place", "written"),
    [
        ("Tromsø", "Tromso"),  # Troms is another place
        ("Þingvellir", "Thingvellir"),
        ("Łódź", "Lodz"),
        ("Ærøskøbing", "Aeroskobing"),
        ("Seyðisfjörður", "Seydisfjordur"),
        ("Weißenburg", "Weissenburg"),
        ("Đakovo", "Dakovo"),
        ("Œting", "Oeting"),
        ("Bǿ", "Bo"),  # ø under an accent
        ("Diyarbakır", "Diyarbakir"),
        ("İstanbul", "Istanbul"),
        ("Áŋŋel", "Annel"),
        ("Ruoŧŧa", "Ruotta"),
        ("Ħamrun", "Hamrun"),
        ("Għargħur", "Gharghur"),
        ("ŊŦ", "NT"),
    ],
)
def test_a_letter_without_an_accent_to_drop_keeps_its_place_in_the_name(place, written):
    assert f"alert, {written}:" in messages.format_alert(place, D, "America/Denver")


def test_the_admins_test_message_is_one_plain_message_with_nothing_to_answer():
    text = messages.TEST_MESSAGE
    assert len(text) <= messages.MAX_CHARS and text.isascii()
    assert not {c for c in text if c not in messages.GSM7_BASIC}
    # What the inReach notifier puts on the wire is the text as written.
    assert messages.to_compact_text(text) == text
    # A "Y" to it would be taken for an answer to some earlier alert.
    assert messages.REPLY_PROMPT not in text and "Reply" not in text


def test_a_notification_is_the_alert_line_with_an_answer_instead_of_a_reply():
    line = messages.format_alert("N Utah", D, "America/Denver")
    assert messages.format_notification(line) == (
        "Aurora alert",
        "N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. "
        "Saw it? Answer yes or no.",
    )
    # The text and the mail keep their wording.
    assert line.endswith("Saw it? Reply Y or N")


def test_a_notification_for_a_place_worth_the_drive_names_the_site_first():
    line = messages.format_reach_alert(
        "Logan UT", D, "SLC", {**D, "visibility_score": 15.0}, 80, "America/Denver"
    )
    title, body = messages.format_notification(line)
    assert title == "Aurora alert"
    assert body == (
        "Logan UT (1h20) 72%. SLC 15%. Kp 6.3, 01:10-01:40 MST. "
        "Saw it? Answer yes or no."
    )


def test_a_notification_without_a_place_starts_at_the_chance():
    # A place too long to fit is left out of the line.
    line = "OpenNight aurora alert: 72% chance. Saw it? Reply Y or N"
    assert messages.format_notification(line)[1] == (
        "72% chance. Saw it? Answer yes or no."
    )
