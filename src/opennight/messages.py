"""
Alert text, built from the channel-neutral ``CheckResult.to_dict()`` payload.

Pure formatting (no I/O, no delivery).  Every channel gets the same compact
alert (an email adds ``format_stop_footer`` under it): one line of at most ``MAX_CHARS`` characters drawn from the
intersection of ASCII and the GSM-7 basic set, so it is a single SMS segment
(a degree sign or em-dash would force UCS-2 and halve the segment length) and
a single inReach satellite message (each one counts against the plan).

    OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 10%, moon 20% down. 01:10-01:40 MST. Saw it? Reply Y or N

When too long, the place name is shortened first, then lower-priority details
are dropped; the Y/N prompt is always kept because the reply is a calibration
label.  A reach ("worth the drive") alert names the site to drive to, its
coordinates, the drive time and the home score, in the same single line:

    OpenNight aurora: Logan UT 41.92,-111.81 (1h20) 62%. SLC 15%. Kp 6.3, 01:10-01:40 MST. Saw it? Reply Y or N

A notification from the site (``format_notification``) is the one exception:
the same line without its first words, which the phone shows as the title,
and ending "Saw it? Answer yes or no.".
  The detailed factors (AOD, PWV, Bortle, horizon, poleward cloud) are not
sent; they are logged in every ``AlertLog`` snapshot.
"""

from __future__ import annotations

import datetime as dt
import functools
import re
import unicodedata
from zoneinfo import ZoneInfo

NAME = "OpenNight"
MAX_CHARS = 160
REPLY_PROMPT = "Saw it? Reply Y or N"
ALERT_SUBJECT = "Aurora alert"
SIGN_IN_SUBJECT = f"Your {NAME} sign-in code"
INVITE_SUBJECT = f"You are invited to {NAME} aurora alerts"
# The admin's test to an inReach: one satellite message, and nothing to answer.
TEST_SUBJECT = f"{NAME} test"
TEST_MESSAGE = (
    f"{NAME} test message. Aurora alerts for this device arrive like this one. "
    "No reply needed."
)
# A notification has no reply: its two buttons, or the page a tap opens, answer.
PUSH_PROMPT = "Saw it? Answer yes or no."
# The member's own test of a phone: nothing to answer.
PUSH_TEST_MESSAGE = "Test. Aurora alerts for your places show up like this."
EMAIL_TEST_MESSAGE = (
    "Test. Aurora alerts for your places come to this address, from this sender. "
    "No reply needed."
)
EMAIL_CONFIRM_SUBJECT = f"Confirm your new address for {NAME}"
EMAIL_CHANGED_SUBJECT = f"Your {NAME} alerts moved to a new address"
EMAIL_UNDONE_SUBJECT = f"Your {NAME} alerts moved back to the old address"

# GSM 03.38 basic character set (escape excluded).
GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
# Safe for both SMS (one GSM-7 segment) and inReach (ASCII only).
_COMPACT_CHARS = frozenset(c for c in GSM7_BASIC if c.isascii() and c.isprintable())

# Characters NFKD can't reduce to ASCII but that have an obvious spelling.
_ASCII_SUBS = {
    "°": "deg",
    "—": "-",
    "–": "-",
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "…": "...",
    "×": "x",
    # Letters of their own, which NFKD leaves whole and the ASCII step would drop.
    "ø": "o",
    "Ø": "O",
    "æ": "ae",
    "Æ": "Ae",
    "œ": "oe",
    "Œ": "Oe",
    "ð": "d",
    "Ð": "D",
    "þ": "th",
    "Þ": "Th",
    "ß": "ss",
    "ẞ": "SS",
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
    "ı": "i",
    "ŋ": "n",
    "Ŋ": "N",
    "ŧ": "t",
    "Ŧ": "T",
    "ħ": "h",
    "Ħ": "H",
}


def to_compact_text(text: str, limit: int = MAX_CHARS) -> str:
    """Single line of ASCII ∩ GSM-7 basic characters, hard-capped at *limit*."""
    # NFKD first: it takes the accent off a letter such as ǿ and leaves the ø.
    text = unicodedata.normalize("NFKD", text)
    for src, dst in _ASCII_SUBS.items():
        text = text.replace(src, dst)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+", " ", text)
    text = "".join(c for c in text if c in _COMPACT_CHARS).strip()
    return text[:limit].rstrip()


def _when(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    when = dt.datetime.fromisoformat(raw)
    return when if when.tzinfo else when.replace(tzinfo=dt.UTC)


def _time_window(d: dict, tz_name: str | None) -> str:
    """
    '01:10-01:40 MST': from the check to the OVATION forecast's valid time.

    This is a nowcast, so the window is short; with no later forecast time it is
    just the check time.  Falls back to UTC ('08:10Z') if the zone is unknown.
    """
    start, end = _when(d.get("checked_at")), _when(d.get("forecast_time"))
    if start is None:
        return ""
    zone: dt.tzinfo = dt.UTC
    if tz_name:
        try:
            zone = ZoneInfo(tz_name)
        except (KeyError, ValueError):
            tz_name = None
    start = start.astimezone(zone)
    label = start.strftime("%H:%M")
    if end is not None and end > start:
        label += "-" + end.astimezone(zone).strftime("%H:%M")
    return label + (f" {start.tzname()}" if tz_name else "Z")


def format_alert(
    address: str, d: dict, tz_name: str | None = None, seen_km: float | None = None
) -> str:
    """
    Format the compact alert (<= 160 chars, ASCII and GSM-7 only) for every channel.

    Priority when trimming: place name, chance (score/100 when uncalibrated),
    Kp, overhead cloud, moon, time window; the Y/N prompt always stays.
    *seen_km* is how far away someone saw the aurora in the last hour, when that
    is why the alert is sent; the text gives it to the nearest 50 km.
    """
    chance = (
        f"{d['visibility_score']:.0f}% chance"
        if d.get("calibrated")
        else f"score {d['visibility_score']:.0f}/100"
    )
    if seen_km is not None:
        away = max(50, round(seen_km / 50) * 50)
        chance = f"seen about {away} km away in the last hour, {chance}"
    # Optional details, highest priority first.
    details: list[str] = []
    if d.get("kp_index") is not None:
        details.append(f"Kp {d['kp_index']:.1f}")
    if d.get("cloud_cover_pct") is not None:
        details.append(f"cloud {d['cloud_cover_pct']:.0f}%")
    # Left out beside a sighting: the place's name needs the room.
    if seen_km is None and d.get("moon_illumination") is not None:
        alt = d.get("moon_altitude_deg")
        down = " down" if alt is not None and alt <= 0 else ""
        details.append(f"moon {d['moon_illumination'] * 100:.0f}%{down}")
    window = _time_window(d, tz_name)

    place = to_compact_text(address)
    while True:
        tail = f": {chance}."
        if details:
            tail += " " + ", ".join(details) + "."
        if window:
            tail += f" {window}."
        tail += f" {REPLY_PROMPT}"
        head = f"{NAME} aurora alert"
        room = MAX_CHARS - len(head) - len(tail) - 2  # ", " before the place
        if room >= 4 or not (details or window):
            break
        # Even an empty place doesn't fit: drop the lowest-priority detail.
        if window:
            window = ""
        else:
            details.pop()
    if room < 4:
        place = ""
    elif len(place) > room:
        place = place[:room].rstrip(" ,.")
    text = f"{head}, {place}{tail}" if place else f"{head}{tail}"
    return to_compact_text(text)


def format_drive(minutes: float) -> str:
    """'45min' or '1h20': an estimate, so rounded to 5 minutes."""
    total = max(5, int(round(minutes / 5.0)) * 5)
    hours, mins = divmod(total, 60)
    return f"{hours}h{mins:02d}" if hours else f"{mins}min"


def _short_chance(d: dict) -> str:
    """'62%' when calibrated (a percent chance), else '62/100' (a score)."""
    return f"{d['visibility_score']:.0f}" + ("%" if d.get("calibrated") else "/100")


def format_reach_alert(
    site: str,
    d: dict,
    home: str,
    home_d: dict,
    drive_minutes: float,
    tz_name: str | None = None,
    coords: tuple[float, float] | None = None,
) -> str:
    """
    Format the compact "worth the drive" alert (<= 160 chars, ASCII and GSM-7 only).

    *site*/*d* are the suggested site and its check payload, *home*/*home_d* the
    subscription's own place and payload.  Always kept: the site's name and
    coordinates, the drive time, both chances and the Y/N prompt.  When too
    long, in order: drop the time window, drop Kp, shorten the home name to 12
    characters, then cut the site name to fit.
    """
    site, home = to_compact_text(site), to_compact_text(home)
    where = f"{coords[0]:.3f},{coords[1]:.3f}" if coords else ""
    kp = f"Kp {d['kp_index']:.1f}" if d.get("kp_index") is not None else ""
    parts = {
        "site": site,
        "where": where,
        "home": home or "Home",
        "kp": kp,
        "window": _time_window(d, tz_name),
    }
    middle = f" ({format_drive(drive_minutes)}) {_short_chance(d)}. "

    def build() -> str:
        name = " ".join(x for x in (parts["site"], parts["where"]) if x) or "site"
        text = f"{NAME} aurora: {name}{middle}{parts['home']} {_short_chance(home_d)}."
        extra = ", ".join(x for x in (parts["kp"], parts["window"]) if x)
        if extra:
            text += f" {extra}."
        return f"{text} {REPLY_PROMPT}"

    steps = (
        lambda: parts.update(window=""),
        lambda: parts.update(kp=""),
        lambda: parts.update(home=parts["home"][:12].rstrip(" ,.")),
        lambda: parts.update(
            site=parts["site"][
                : max(0, len(parts["site"]) - (len(build()) - MAX_CHARS))
            ].rstrip(" ,.")
        ),
    )
    for step in steps:
        if len(build()) <= MAX_CHARS:
            break
        step()
    return to_compact_text(build())


def format_notification(alert: str) -> tuple[str, str]:
    """
    Return the title and the body of the notification for an alert line.

    The line is ``format_alert``'s or ``format_reach_alert``'s.  A phone shows
    the app's name and the title over the body, so the body starts at the
    place, and it ends with ``PUSH_PROMPT``: nobody can reply to a notification.
    """
    body = alert.removesuffix(REPLY_PROMPT) + PUSH_PROMPT
    body = body.removeprefix(f"{NAME} aurora alert").removeprefix(f"{NAME} aurora")
    return ALERT_SUBJECT, body.lstrip(",: ")


_tf = None


@functools.lru_cache(maxsize=1024)  # a member's reports repeat a few places
def site_timezone(lat: float, lon: float) -> str | None:
    """IANA zone name at a site (timezonefinder: local data, no network)."""
    global _tf
    if _tf is None:
        from timezonefinder import TimezoneFinder

        _tf = TimezoneFinder()
    return _tf.timezone_at(lat=lat, lng=lon)


def format_sign_in(code: str, minutes: int) -> str:
    """Body of the email that carries a member's sign-in code (email only)."""
    return (
        f"Your {NAME} sign-in code is\n\n    {code}\n\n"
        f"Type it into the page that asked for it.  It works for {minutes} minutes, "
        "and the browser you type it in stays signed in.\n\n"
        "Nobody from this server will ask you for the code, so do not pass it on.\n\n"
        "If you did not ask for it, ignore this message: nothing has changed."
    )


def format_invite(page: str, admin: str) -> str:
    """Body of the email that tells a person the admin added their address (email only)."""
    return (
        f"{admin} added this address to {NAME}, their aurora alert server.  It "
        "emails you when the aurora may be visible from a place you choose.\n\n"
        "To choose your places, open\n\n"
        f"    {page}\n\n"
        "enter this address, and type the code the page mails you.\n\n"
        "You get no alerts until you add a place there.  If you did not expect "
        "this, ignore this message."
    )


def format_email_confirm(link: str) -> str:
    """Body of the email that asks a new address to confirm an email change."""
    return (
        f"Someone who gets {NAME} aurora alerts asked to have them sent to this "
        "address from now on.\n\n"
        "If that was you, open this link and press the button on the page:\n\n"
        f"{link}\n\n"
        "The link works for 24 hours.  Until the button is pressed the alerts "
        "keep going to the old address.\n\n"
        "If it was not you, ignore this message: nothing has changed."
    )


def format_stop_footer(link: str) -> str:
    """Return what an alert email adds under the alert: the link that stops these emails."""
    return f"\n\nStop these emails: {link}"


def format_email_changed(new_address: str, undo_link: str) -> str:
    """Body of the notice to the old address after a change; *new_address* is masked."""
    return (
        f"Your {NAME} aurora alerts now go to {new_address} and no longer to this "
        "address.  The change was made from your My sky page and confirmed "
        "from the new address.  Sign-in codes now go there too.\n\n"
        "If that is what you wanted, do nothing.\n\n"
        "If you did not do this, or it was a mistake, open this link within "
        "7 days and press the button on the page.  Your alerts then come to "
        "this address again:\n\n"
        f"{undo_link}"
    )


def format_email_undone(old_address: str) -> str:
    """Body of the notice to the address an undo took the alerts from; *old_address* is masked."""
    return (
        f"Your {NAME} aurora alerts go to {old_address} again and no longer to this "
        "address.  The change of address was undone with the link that was "
        "mailed to the old address.  Sign-in codes go there again.\n\n"
        "If you did not expect this, tell the person who runs the server."
    )
