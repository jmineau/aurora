"""
Application settings loaded from a .env file.

All factor weights are exponents in the weighted-product visibility model.
A weight of 1.0 applies the factor linearly; higher values penalise that
factor more harshly; 0.0 disables it entirely.
"""

import re
from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

# The repository's data/ folder: the rasters, the calibration and the elevation cache.
DATA_DIR = Path(__file__).parent.parent.parent / "data"


# What channels.email.normalize_address accepts, lower-cased.  That module imports
# this one, so the pattern is repeated here; a test holds the two together.
_EMAIL = re.compile(r"[a-z0-9._%+\-']+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)+")
# A phone number: a subscriber's (channels.sms) and the one Twilio sends from.
E164 = re.compile(r"\+[1-9]\d{6,14}")


class Settings(BaseSettings):
    # ── Twilio ────────────────────────────────────────────────────────────────
    # Optional: leave all three blank to run collect-only (snapshots are logged
    # every cycle, alerts are logged instead of texted).  Set all three or none.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""  # E.164, e.g. +12125551234

    # ── Garmin inReach (optional) ─────────────────────────────────────────────
    # Alerts reach an inReach through Garmin's legacy email-reply page (the
    # inreachlink.com link in any email from the device or the Messenger app).
    # INREACH_REPLY_ADDRESS is the aurora mailbox the device messages; leave it
    # blank to log inReach alerts instead of sending.  The page normally names
    # the reply address itself; this is the fallback.  Undocumented and scraped:
    # see docs/roadmap.md (risks).
    inreach_reply_address: str = ""
    inreach_base_url: str = "https://explore.garmin.com"
    inreach_timeout_seconds: float = 20.0

    # ── Email alerts (optional, SMTP) ─────────────────────────────────────────
    # Free, unlike SMS: any mailbox works (a Gmail app
    # password on smtp.gmail.com:587 is enough).  Set SMTP_HOST, SMTP_USER and
    # SMTP_PASSWORD together, or none to log email alerts instead of sending.
    # Port 465 uses implicit TLS; anything else uses STARTTLS.  SMTP_FROM
    # defaults to SMTP_USER; replies go there, so point the IMAP_* mailbox at it.
    # It may carry the name mail apps show: OpenNight <aurora@example.net>.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_timeout_seconds: float = 20.0

    # ── Mailbox (optional, IMAP) ──────────────────────────────────────────────
    # Polled for inReach messages (Y/N replies become observations, anything else
    # is a pairing request: logged, and listed with its token at GET /pairings)
    # and for Y/N replies from email subscribers.
    # Set IMAP_HOST, IMAP_USER and IMAP_PASSWORD together, or none of them.
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_poll_seconds: int = 120

    # ── Notifications from the site (optional, web push) ──────────────────────
    # A member turns them on from the member page, on each phone or browser.
    # They are signed with this server's own key pair: `opennight push-keys`
    # prints a new one.  VAPID_SUBJECT is how a push service reaches the host
    # about them: mailto:you@example.net, or an https address.  Set all three
    # or none; without them the page offers no notifications.  A new pair ends
    # the notifications of every phone until it turns them on again.
    vapid_private_key: str = ""
    vapid_public_key: str = ""
    vapid_subject: str = ""

    # ── Failure notices (optional) ────────────────────────────────────────────
    # ntfy topic URL (e.g. https://ntfy.sh/<secret-topic>).  When an alert fails
    # to send, a one-line notice is POSTed here; also when three checks in a row
    # could score nothing, and when one can again.
    ntfy_url: str = ""

    # ── Scheduling ────────────────────────────────────────────────────────────
    check_interval_minutes: int = 30
    # Minimum gap between SMS alerts for the same subscription (anti-spam).
    alert_cooldown_hours: int = 6
    # Per-recipient send cap: minimum gap between alerts to the same recipient
    # across all of its subscriptions (each inReach message and SMS is billed).
    # When several locations qualify in one cycle only the best-scoring one is
    # alerted.
    recipient_alert_gap_hours: float = 6.0

    # ── Reach ("worth the drive", reach.py) ───────────────────────────────────
    # A site must beat the subscription's threshold, and the home score, by
    # this many points per hour of driving.
    reach_penalty_per_hour: float = 10.0
    # OSRM server asked for the road nearest each site and the drive time from
    # home (roads.py).  It is sent the coordinates of the subscription and of
    # its sites.  Blank: no road check, drive times are straight-line estimates.
    osrm_url: str = "https://router.project-osrm.org"

    # Validate the X-Twilio-Signature on the inbound-SMS webhook.  Without it
    # anyone who can reach the server can stop a number's alerts or add false
    # labels, on any channel.  Turn off only for local testing.
    twilio_validate_signature: bool = True

    # ── Server ────────────────────────────────────────────────────────────────
    # Bind address for `opennight serve`.  Change the port if 8000 is taken
    # (e.g. by Pi-hole's web UI on a home server).
    host: str = "0.0.0.0"
    port: int = 8000

    # ── Web dashboard / admin (optional) ──────────────────────────────────────
    # The public dashboard at / is read-only and always on.  The admin page at
    # /admin (and /api/admin/*) answers 404 unless ADMIN_PASSWORD or ADMIN_EMAIL
    # gives it a way in; with the password it asks for HTTP Basic credentials
    # (user "admin").  Use a long random password
    # (>= 12 chars): see docs/service-design.md.
    admin_password: str = ""
    # The email address of the member who hosts this instance.  With the member
    # page on, that member's sign-in opens /admin too (an "Admin" link on
    # /account).  Blank = /admin opens with the password only.
    admin_email: str = ""

    # The address people reach this server at, e.g. https://aurora.example.net.
    # It is the start of the links the member page mails, and of the link and
    # the headers in an alert email that stop the emails (a mail program's own
    # button needs it to be https and reachable from the internet).  Blank =
    # the member page (/account, /api/member/*) answers 404.
    public_base_url: str = ""

    # Folder for the photos members attach to their reports (one JPEG per
    # report, at most 3 MB).  Blank = no photos.  The folder must exist: the
    # server never creates it, so a drive that is not mounted refuses an
    # upload instead of filling the disk under the mount point.  For that, name
    # a folder below the mount point, not the mount point itself.
    photo_dir: str = ""
    # The photos a member shares are listed in public.json in that folder, with
    # their place blurred, and shown on the public map and in the gallery.

    # Map grid: cells over this box.  Each cell costs a few milliseconds of
    # scoring every 15 minutes while someone looks at the map.  The default
    # (North America, 1 x 1 deg) is 4830 cells; the cap is 6000.
    grid_lat_min: float = 27.5
    grid_lat_max: float = 70.0
    grid_lat_step: float = 1.0
    grid_lon_min: float = -167.5
    grid_lon_max: float = -52.5
    grid_lon_step: float = 1.0

    # ── Persistence ───────────────────────────────────────────────────────────
    database_url: str = "sqlite:///aurora.db"

    # Unused.  Kept because an unknown setting stops the server from starting, and
    # older copies of .env.example had this one.
    opentopography_api_key: str = ""

    # ── Viewing geometry ──────────────────────────────────────────────────────
    # Aurora emission altitude used to project the poleward oval onto the sky.
    # 110 km ≈ green line (visual); raise toward 200–400 km to weight red aurora.
    aurora_emission_km: float = 110.0

    # ── Factor weights (exponents in the weighted-product model) ──────────────
    # Aurora source (OVATION probability)
    weight_ovation: float = 1.0
    # Geomagnetic activity (Kp index) – complements OVATION
    weight_kp: float = 0.5
    # Cloud cover – raised weight penalises cloud more harshly
    weight_cloud: float = 1.5
    # Aerosol optical depth
    weight_aod: float = 1.0
    # Site elevation (higher = less column, less likely to be below cloud deck)
    weight_elev: float = 0.3
    # Lunar illumination (full moon raises sky background)
    weight_moon: float = 0.5
    # Light pollution (Bortle class)
    weight_lp: float = 0.5
    # Precipitable water vapour (humidity proxy for haze / thin cloud)
    weight_pwv: float = 0.3
    # Poleward horizon (topographic obstruction).  0 by default: the horizon is
    # already applied as the gate in geometry.visible_aurora, so a
    # non-zero exponent here charges the same ridge twice.  f_horiz is still
    # computed and logged, so the calibration fit can give it a weight.
    weight_horiz: float = 0.0

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        # The error of a wrong setting stops the server and lands in its log.
        "hide_input_in_errors": True,
    }

    @property
    def sms_enabled(self) -> bool:
        """
        True when Twilio is configured; False means collect-only mode.

        The number counts only if it is one: a placeholder left in ``.env``
        (``+1XXXXXXXXXX``) would have every text refused by Twilio while
        ``/health`` says SMS is on.  Not a validation error, so that a server
        with such a ``.env`` still starts; ``main.py`` warns instead.
        """
        number = re.sub(r"[\s\-]", "", self.twilio_from_number)
        return bool(self.twilio_account_sid) and bool(E164.fullmatch(number))

    @property
    def inreach_enabled(self) -> bool:
        """True when inReach alerts are actually POSTed to Garmin."""
        return bool(self.inreach_reply_address)

    @property
    def email_enabled(self) -> bool:
        """True when email alerts are actually sent over SMTP."""
        return bool(self.smtp_host)

    @property
    def push_enabled(self) -> bool:
        """True when notifications are really sent to the phones' push services."""
        return bool(self.vapid_private_key)

    @property
    def admin_enabled(self) -> bool:
        """True when ADMIN_PASSWORD is set: it opens /admin and locks the JSON API."""
        return bool(self.admin_password)

    @property
    def admin_member_enabled(self) -> bool:
        """True when a member's sign-in opens /admin (ADMIN_EMAIL and the member page)."""
        return bool(self.admin_email and self.public_base_url)

    @property
    def admin_page_enabled(self) -> bool:
        """True when /admin answers at all, by the password or by the admin's sign-in."""
        return self.admin_enabled or self.admin_member_enabled

    @property
    def public_photos(self) -> Path:
        """The list of the photos members share, which the public pages read."""
        return Path(self.photo_dir) / "public.json"

    @property
    def member_enabled(self) -> bool:
        """True when the member page is switched on (PUBLIC_BASE_URL set)."""
        return bool(self.public_base_url)

    @field_validator("public_base_url")
    @classmethod
    def _public_base_url_form(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not v.startswith(("https://", "http://")):
            raise ValueError(
                "PUBLIC_BASE_URL must start with https:// or http:// (or be blank)."
            )
        return v

    @field_validator("vapid_subject")
    @classmethod
    def _vapid_subject_form(cls, v: str) -> str:
        v = v.strip()
        # A push service refuses every message signed with another kind.
        if v and not v.startswith(("mailto:", "https://")):
            raise ValueError(
                "VAPID_SUBJECT must start with mailto: or https:// (or be blank)."
            )
        return v

    @field_validator("admin_email")
    @classmethod
    def _admin_email_form(cls, v: str) -> str:
        # Member addresses are stored lower-cased (channels.email.normalize_address).
        v = v.strip().lower()
        if v and not _EMAIL.fullmatch(v):
            raise ValueError(
                "ADMIN_EMAIL must be a plain address like name@example.com (or blank)."
            )
        return v

    @model_validator(mode="after")
    def _admin_password_strength(self) -> "Settings":
        if self.admin_password and len(self.admin_password) < 12:
            raise ValueError(
                "ADMIN_PASSWORD must be at least 12 characters (or blank to disable /admin)."
            )
        return self

    @model_validator(mode="after")
    def _grid_sane(self) -> "Settings":
        if self.grid_lat_step <= 0 or self.grid_lon_step <= 0:
            raise ValueError("GRID_LAT_STEP and GRID_LON_STEP must be positive.")
        if not (-90 <= self.grid_lat_min < self.grid_lat_max <= 90):
            raise ValueError("Need -90 <= GRID_LAT_MIN < GRID_LAT_MAX <= 90.")
        if not (-180 <= self.grid_lon_min < self.grid_lon_max <= 180):
            raise ValueError("Need -180 <= GRID_LON_MIN < GRID_LON_MAX <= 180.")
        n = ((self.grid_lat_max - self.grid_lat_min) / self.grid_lat_step) * (
            (self.grid_lon_max - self.grid_lon_min) / self.grid_lon_step
        )
        if n > 6000:
            raise ValueError(
                "The map grid is capped at 6000 cells; use a coarser step or a smaller box."
            )
        return self

    @property
    def imap_enabled(self) -> bool:
        """True when the mailbox poller (pairing + inReach replies) should run."""
        return bool(self.imap_host)

    @model_validator(mode="after")
    def _credentials_all_or_none(self) -> "Settings":
        # A half-filled group is almost certainly a mistake; fail loudly rather
        # than silently switching that service off.
        for group in (
            ("twilio_account_sid", "twilio_auth_token", "twilio_from_number"),
            ("smtp_host", "smtp_user", "smtp_password"),
            ("imap_host", "imap_user", "imap_password"),
            ("vapid_private_key", "vapid_public_key", "vapid_subject"),
        ):
            given = [bool(getattr(self, name)) for name in group]
            if any(given) and not all(given):
                names = ", ".join(group).upper()
                raise ValueError(f"Set {names} together, or none of them.")
        return self


settings = Settings()
