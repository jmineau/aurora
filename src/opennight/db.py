"""
SQLAlchemy ORM models.

Tables:
  Recipient    – one row per (channel, address): who alerts go to, and the
                 token that signs that person in to the member page
                 (member.py).  ``Subscription.recipient_id`` points here; the
                 ``recipient`` string on each subscription stays, and the check
                 cycle and the replies still read it.
  Subscription – one row per (channel, recipient, location).  ``channel`` names
                 the Notifier ("sms" or "inreach", see channels/) and
                 ``recipient`` is its address (an E.164 phone number, or an
                 inReach conversation key).  Elevation and horizon
                 are cached here after the first check so they don't need
                 to be re-fetched; Bortle follows the raster every cycle.
  AlertLog     – one row per check cycle per subscription, whether or not an
                 alert was sent.  This is the feature store for calibration:
                 every row carries the full factor vector + score + outcome.
  Observation  – a ground-truth label: did a user actually see the aurora at a
                 place and time?  Linked to the nearest AlertLog snapshot so it
                 inherits that check's factor vector.  See docs/roadmap.md and
                 AGENTS.md (Calibration).
  ReachSite    – a candidate viewing site on the coarse "worth the drive" grid
                 (reach.py), shared by every subscription whose drive radius
                 covers it, with its static factors cached like a
                 Subscription's.  A reach alert's snapshot is an AlertLog row
                 with ``site_id`` set.
  PushDevice   – a phone or browser that shows a member's notifications: the
                 address and keys its push service gave the page
                 (channels/push.py).  A member can have several.
  InReachConversation – one Garmin conversation (device ↔ aurora mailbox):
                 the stable ids scraped from Garmin's reply page plus the
                 newest per-message token/guid.  inReach subscriptions point
                 at it by ``conversation_key``; one with no active
                 subscription is a pending pairing (GET /pairings).

There is no migration framework: ``init_db`` runs small, idempotent SQLite
migrations in ``_migrate`` before ``create_all``.  Add a step there for any
change to an existing table (``create_all`` only creates missing tables).
"""

import asyncio
import datetime as dt
import hashlib
import logging
import secrets
from typing import cast

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)
from sqlalchemy.schema import CreateTable

from opennight.config import settings

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
    # A connection for each thread that can ask for one (40 for requests, the
    # executor's, the event loop): with too few, the loop would wait for a
    # connection while the requests that hold them wait for the write lock.
    max_overflow=70,
    # A failed statement is logged with its text.  Its values would put a
    # member's token or sign-in code in the log.
    hide_parameters=True,
)
SessionLocal = sessionmaker(bind=engine)


@event.listens_for(engine, "checkout")
def _set_lock_wait(dbapi_connection, _record, _proxy) -> None:
    """
    Wait up to 30 s for SQLite's write lock in a worker thread, 5 s on the event loop.

    A commit on a slow SD card can hold the lock for longer than sqlite3's
    default 5 s.  The check cycle's writes run on the event loop, where a wait
    stops every other request, so there it stays at 5 s.
    """
    try:
        asyncio.get_running_loop()
        wait_ms = 5_000
    except RuntimeError:
        wait_ms = 30_000
    dbapi_connection.execute(f"PRAGMA busy_timeout = {wait_ms}")


log = logging.getLogger(__name__)


def utcnow() -> dt.datetime:
    """
    Return the current UTC time as a naive datetime.

    All timestamps in the DB are naive UTC (SQLite has no timezone support, so
    mixing aware/naive values would raise on comparison). Use this everywhere a
    DB-bound "now" is needed, instead of the deprecated datetime.utcnow().
    """
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


def new_token() -> str:
    """Return a new token for a sign-in or a link: 32 random bytes, URL-safe."""
    return secrets.token_urlsafe(32)


class Recipient(Base):
    """
    Who alerts go to: one address on one channel.

    ``manage_token`` is not a sign-in (those are ``SignIn`` rows) and is never
    handed out.  It changes whenever all of this person's sign-ins end, so that
    a write decided before that can tell (member._write).  The ``signin_*``
    columns hold the code that is mailed on request, good for a few minutes and
    a few tries, and traded for a sign-in (member.py).

    The ``pending_*`` columns hold an email change that the new address has
    not confirmed yet (member.py); all three are NULL when there is none.
    The ``undo_*`` columns hold the way back after a confirmed change: the
    address it left, and the token in the undo link mailed there.

    ``unsubscribe_token`` is in the link of every alert email and can only stop
    this recipient's alerts.  NULL until the first one (cycle.py), and again
    after a change of address.
    """

    __tablename__ = "recipients"
    __table_args__ = (UniqueConstraint("channel", "address"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String)
    address: Mapped[str] = mapped_column(String)
    manage_token: Mapped[str] = mapped_column(String, unique=True, default=new_token)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )
    pending_address: Mapped[str | None] = mapped_column(String)
    pending_token: Mapped[str | None] = mapped_column(String)
    pending_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    undo_address: Mapped[str | None] = mapped_column(String)
    undo_token: Mapped[str | None] = mapped_column(String)
    undo_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    unsubscribe_token: Mapped[str | None] = mapped_column(
        String, unique=True, index=True
    )
    signin_code: Mapped[str | None] = mapped_column(String)
    signin_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    signin_tries: Mapped[int | None] = mapped_column(Integer)
    # When the member first agreed to the photo rules, and when the host
    # closed the account for breaking them (opennight photos bar): no alerts, no
    # sign-in, no public photos, until opennight photos allow.
    photo_terms_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    barred_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


def recipient_for(db: Session, channel: str, address: str) -> Recipient:
    """Get the Recipient for an address, adding it (flushed, not committed) if new."""
    row = db.query(Recipient).filter_by(channel=channel, address=address).first()
    if row is None:
        row = Recipient(channel=channel, address=address)
        db.add(row)
        db.flush()
    return row


# A browser that has not been used for this long is signed out.
SIGN_IN_TTL = dt.timedelta(days=90)


class SignIn(Base):
    """
    One browser a person is signed in on.

    The browser has the token; here is only its SHA-256, so a copy of the
    database holds no browser's sign-in.  (The token is 32 random bytes: a
    plain hash of it cannot be guessed back.)  ``used_at`` is right to a day.
    """

    __tablename__ = "sign_ins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("recipients.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    used_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def add_sign_in(db: Session, recipient_id: int) -> str:
    """Sign one more browser in and return its token; the caller commits."""
    db.query(SignIn).filter(SignIn.used_at <= utcnow() - SIGN_IN_TTL).delete()
    token = new_token()
    db.add(SignIn(recipient_id=recipient_id, token_hash=_token_hash(token)))
    return token


def end_sign_in(db: Session, token: str) -> None:
    """Sign out the browser that has *token*; the caller commits."""
    db.query(SignIn).filter(SignIn.token_hash == _token_hash(token)).delete()


def end_sign_ins(db: Session, recipient_id: int) -> None:
    """
    Sign out every browser of a recipient; the caller commits.

    The caller also gives the recipient a new ``manage_token``.
    """
    db.query(SignIn).filter(SignIn.recipient_id == recipient_id).delete()


def signed_in(db: Session, token: str) -> Recipient | None:
    """
    Return whose browser sent *token*, or None; each use starts the 90 days again.

    A closed account has no valid token.  Commits when it notes the use, once a
    day, and reads the row after that: what it returns goes with the
    ``manage_token`` the sign-in was checked against.
    """
    now = utcnow()
    mine = (
        db.query(Recipient, SignIn)
        .join(SignIn, SignIn.recipient_id == Recipient.id)
        .filter(
            SignIn.token_hash == _token_hash(token),
            SignIn.used_at > now - SIGN_IN_TTL,
            Recipient.barred_at.is_(None),
        )
    )
    found = mine.first()
    if found and found[1].used_at < now - dt.timedelta(days=1):
        db.query(SignIn).filter(SignIn.id == found[1].id).update({SignIn.used_at: now})
        db.commit()
        found = mine.first()
    return found[0] if found else None


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # Delivery channel (a key of channels._REGISTRY) and that channel's address.
    channel: Mapped[str] = mapped_column(String, default="sms", server_default="sms")
    recipient: Mapped[str] = mapped_column(String, index=True)
    # The Recipient with the same (channel, recipient).  The member page finds a
    # person's places by it; NULL rows are filled at the next start (_migrate).
    recipient_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("recipients.id"), index=True
    )
    address: Mapped[str] = mapped_column(String)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    # Minimum composite visibility score (0–100) that triggers an alert.
    threshold: Mapped[float] = mapped_column(Float, default=30.0, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )
    last_alerted_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    # Elevation and horizon are cached after the first check; Bortle follows the raster.
    elevation_m: Mapped[float | None] = mapped_column(Float)
    horizon_deg: Mapped[float | None] = mapped_column(Float)
    bortle: Mapped[float | None] = mapped_column(Float)

    # Reach ("worth the drive"): lat/lon is the home point; when set, sites
    # within this many minutes' drive are scored too (reach.py).  NULL = off.
    max_drive_minutes: Mapped[int | None] = mapped_column(Integer)
    # Also alert when someone reports seeing the aurora within this many km
    # (cycle._recent_sightings), whatever the score.  NULL = off.
    sighting_km: Mapped[int | None] = mapped_column(Integer)
    # Set when the member took the place off their page.  The row stays, switched
    # off, so its snapshots and reports keep their place and its id is never
    # given to another place.  Whatever lists places or switches them on leaves
    # these out.
    removed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # What the member calls the place ("Home"): shown, and named in an alert,
    # instead of the address, which stays what the place was added as.
    nickname: Mapped[str | None] = mapped_column(String)
    # The channels of an email member's place, each on unless switched off:
    # "App", the member's devices (PushDevice) when they have one, and "Email",
    # which goes anyway when no device can be, or was, notified (cycle.py).
    notify: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=True
    )
    email: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=True
    )

    alerts: Mapped[list["AlertLog"]] = relationship(back_populates="subscription")
    observations: Mapped[list["Observation"]] = relationship(
        back_populates="subscription"
    )

    @property
    def phone(self) -> str | None:
        """The phone number for SMS subscriptions (kept for API compatibility)."""
        return self.recipient if self.channel == "sms" else None


class AlertLog(Base):
    """Records every condition check so users can audit what triggered an alert."""

    __tablename__ = "alert_log"
    # Replies and reports look up a recipient's snapshots by time; the table
    # grows by a row per subscription per cycle and is never pruned.
    __table_args__ = (
        Index("ix_alert_log_subscription_checked", "subscription_id", "checked_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # Nullable: backfilled snapshots reconstruct conditions for an ad-hoc sighting
    # that has no subscription behind it.
    subscription_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("subscriptions.id")
    )
    checked_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )
    # The scoring inputs (score.FactorBundle), which are the calibration features:
    # aurora above the horizon, effective cloud on the sight line, moonlight 0
    # while the moon is down.  Live rows logged by a server without PR #33 hold the
    # total overhead cloud and the moon's phase instead.
    ovation_prob: Mapped[float | None] = mapped_column(Float)
    kp_index: Mapped[float | None] = mapped_column(Float)
    cloud_cover: Mapped[float | None] = mapped_column(Float)
    aod: Mapped[float | None] = mapped_column(Float)
    elevation_m: Mapped[float | None] = mapped_column(Float)
    horizon_deg: Mapped[float | None] = mapped_column(Float)
    bortle: Mapped[float | None] = mapped_column(Float)
    moon_illumination: Mapped[float | None] = mapped_column(Float)
    pwv_mm: Mapped[float | None] = mapped_column(Float)
    # Final score and outcome
    visibility_score: Mapped[float | None] = mapped_column(Float)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)
    # True for snapshots reconstructed from the archives (backfill.py).
    backfilled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)
    # Reach alerts: the factors above are those at this site, not at the
    # subscription's home point (which has its own snapshot in the same cycle).
    # NULL = home snapshot.
    site_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("reach_sites.id"))

    # How far away, in km, the sighting was that this alert was sent for: the
    # score alone would not have sent it.  The fit leaves these rows out.
    seen_km: Mapped[float | None] = mapped_column(Float)

    # What became of the alert this check tried to send (channels.Delivery.status):
    # "sent", "collected" (collect-only) or "failed", with the reason, the
    # recipient masked.  NULL: no alert was tried, or the row is older than this.
    # On the snapshot the alert was about; a failed one has only the home snapshot.
    delivery_status: Mapped[str | None] = mapped_column(String)
    delivery_error: Mapped[str | None] = mapped_column(String)
    # The notification of this alert (channels/push.py): the one-time key it
    # carried, set when a push service took it, and when the phone said it
    # had shown it.  The key answers the alert without a sign-in (member.py).
    push_key: Mapped[str | None] = mapped_column(String, index=True)
    push_shown_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    subscription: Mapped["Subscription | None"] = relationship(back_populates="alerts")
    observations: Mapped[list["Observation"]] = relationship(back_populates="alert_log")
    site: Mapped["ReachSite | None"] = relationship()


class ReachSite(Base):
    """
    A candidate viewing site: one node of the global reach grid.

    ``grid_key`` is ``"<spacing km>:<row>:<col>"`` (see ``lattice.lattice_points``),
    so subscriptions with overlapping radii share rows.  Elevation and poleward
    horizon are fetched once and Bortle follows the raster every cycle; ``name`` is a
    reverse-geocoded place name, looked up the first time the site is alerted.
    """

    __tablename__ = "reach_sites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    grid_key: Mapped[str] = mapped_column(String, unique=True, index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    elevation_m: Mapped[float | None] = mapped_column(Float)
    horizon_deg: Mapped[float | None] = mapped_column(Float)
    bortle: Mapped[float | None] = mapped_column(Float)
    name: Mapped[str | None] = mapped_column(String)


class Observation(Base):
    """
    A ground-truth aurora sighting report used to calibrate the model.

    Each observation records whether the aurora was actually visible
    (``saw_aurora``) at a place and time, plus an optional intensity.  It is
    linked to the nearest ``AlertLog`` snapshot (``alert_log_id``) so the
    calibration fit can recover the factor vector that was present when the
    observation was made.  The confusion-matrix class (TP/FP/FN/TN) is *derived*
    at fit time from (``alert_log.alerted``, ``saw_aurora``) — it is not stored.

    ``subscription_id``/``alert_log_id`` are nullable so ad-hoc reports (a
    sighting at an arbitrary location, or a reply we couldn't link) are still
    captured; such rows just lack a factor vector until one is attached.
    """

    __tablename__ = "observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )

    # What was observed.
    observed_at: Mapped[dt.datetime] = mapped_column(DateTime)
    saw_aurora: Mapped[bool] = mapped_column(Boolean)
    # Optional ordinal strength: 0 nothing, 1 camera-only/faint, 2 visible glow,
    # 3 structured/bright.  Enables a graded model later; None if unspecified.
    intensity: Mapped[int | None] = mapped_column(Integer)
    # The sky as the observer saw it: "clear", "partly" or "cloudy"; None if not
    # asked.  To check the cloud data against, not an input of the fit.
    clouds: Mapped[str | None] = mapped_column(String)
    # How the newest answer arrived: "sms_reply", "email_reply", "inreach_reply",
    # "push_reply" (a notification's button or the page it opens),
    # "member_page", "report_api", "backfill" or "manual".
    source: Mapped[str] = mapped_column(String, default="report_api")
    note: Mapped[str | None] = mapped_column(String)

    # Who/where.  Kept even when a subscription is linked, so ad-hoc reports (no
    # subscription) are still usable.
    # ``phone``: on older SMS rows only, no longer written; use ``recipient``.
    phone: Mapped[str | None] = mapped_column(String, index=True)
    # Sender address on any channel; used for linking.
    recipient: Mapped[str | None] = mapped_column(String, index=True)
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    # The place as the member typed it, on a report away from their subscriptions.
    place: Mapped[str | None] = mapped_column(String)
    # The member's photo of that night: a random file name in PHOTO_DIR.  Not
    # the row's id, which SQLite gives to another row once this one is deleted.
    photo: Mapped[str | None] = mapped_column(String)
    # When the member chose to show the photo to everyone; NULL = private.
    photo_public_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    # Links to the feature snapshot and originating subscription.
    subscription_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("subscriptions.id")
    )
    alert_log_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("alert_log.id")
    )

    subscription: Mapped["Subscription | None"] = relationship(
        back_populates="observations"
    )
    alert_log: Mapped["AlertLog | None"] = relationship(back_populates="observations")


class PushDevice(Base):
    """
    A phone or browser that shows a member's notifications (channels/push.py).

    What the browser's push service gave the page when the member turned
    notifications on: an address (``endpoint``) and the two keys a message to
    it is encrypted with.  A member can have several.  ``gone_at`` is when the
    push service said the address no longer exists (the app was removed, its
    data cleared): it is not tried again.
    """

    __tablename__ = "push_devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recipient_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("recipients.id"), index=True
    )
    endpoint: Mapped[str] = mapped_column(String, unique=True)
    p256dh: Mapped[str] = mapped_column(String)
    auth: Mapped[str] = mapped_column(String)
    # "Chrome on Android": from the browser's User-Agent, to tell them apart.
    label: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    gone_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class InReachConversation(Base):
    """
    A Garmin inReach / Messenger conversation with the aurora mailbox.

    Garmin's reply link token and the page's message ``Guid`` change with every
    message the device sends; ``ConversationId`` and the two Messenger account
    ids do not.  So the conversation is the stable identity: an inReach
    ``Subscription.recipient`` is this row's ``conversation_key``, and the
    mailbox poller refreshes ``latest_token``/``latest_message_guid`` on every
    message so alerts reply to the newest one.  ``resolved_at`` is when the ids
    were last read from Garmin's page (the send path re-reads after 24 h).
    """

    __tablename__ = "inreach_conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ConversationId, or "legacy:<Guid>" for an old-style page without one.
    conversation_key: Mapped[str] = mapped_column(String, unique=True, index=True)
    messenger: Mapped[bool] = mapped_column(
        Boolean, default=True
    )  # page's isGSR56C flag
    conversation_id: Mapped[str | None] = mapped_column(String)
    messenger_account_id: Mapped[str | None] = mapped_column(String)
    sender_messenger_account_id: Mapped[str | None] = mapped_column(String)
    reply_address: Mapped[str | None] = mapped_column(String)
    page_url: Mapped[str | None] = mapped_column(
        String
    )  # the reply page; Origin/Referer for the POST
    latest_token: Mapped[str] = mapped_column(String, index=True)
    latest_message_guid: Mapped[str] = mapped_column(String)
    message_id: Mapped[str] = mapped_column(String, default="0")
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # From the email: shown at GET /pairings.
    sender: Mapped[str | None] = mapped_column(String)
    last_message: Mapped[str | None] = mapped_column(String)
    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )
    last_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=utcnow, nullable=True
    )


# ── Schema migrations (SQLite, idempotent) ────────────────────────────────────


def _columns(bind: Engine, table: str) -> set[str] | None:
    insp = inspect(bind)
    if not insp.has_table(table):
        return None
    return {c["name"] for c in insp.get_columns(table)}


def _migrate_subscription_channel(bind: Engine) -> None:
    """
    subscriptions.phone → (channel="sms", recipient=phone).

    SQLite can't drop the old NOT NULL ``phone`` column in place, so the table
    is rebuilt (create new, copy, drop old, rename) with foreign keys off;
    ids are preserved so alert_log/observations links stay valid.
    """
    cols = _columns(bind, "subscriptions")
    if cols is None or "recipient" in cols:
        return
    table = cast(Table, Subscription.__table__)
    scratch = MetaData()
    # The copy's foreign key to recipients must resolve to emit the DDL.
    cast(Table, Recipient.__table__).to_metadata(scratch)
    new = table.to_metadata(scratch, name="subscriptions_new")
    keep = [c.name for c in table.columns if c.name in cols]
    with bind.connect() as conn:
        # PRAGMA foreign_keys is ignored inside a transaction: set it, then commit
        # SQLAlchemy's autobegun one.  (SQLite's default, and this app's, is OFF.)
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        with conn.begin():
            # Leftover from an interrupted earlier attempt (pysqlite runs DDL
            # outside the transaction, so a failed copy can leave it behind).
            conn.exec_driver_sql("DROP TABLE IF EXISTS subscriptions_new")
            conn.execute(CreateTable(new))
            conn.exec_driver_sql(
                f"INSERT INTO subscriptions_new (channel, recipient, {', '.join(keep)}) "
                f"SELECT 'sms', phone, {', '.join(keep)} FROM subscriptions"
            )
            conn.exec_driver_sql("DROP TABLE subscriptions")
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions_new RENAME TO subscriptions"
            )
            for index in table.indexes:
                index.create(conn, checkfirst=True)
    log.info("Migrated subscriptions: phone -> channel='sms', recipient.")


def _migrate_observation_recipient(bind: Engine) -> None:
    """Add observations.recipient, filled from phone for existing rows."""
    cols = _columns(bind, "observations")
    if cols is None or "recipient" in cols:
        return
    with bind.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE observations ADD COLUMN recipient VARCHAR")
        conn.exec_driver_sql(
            "UPDATE observations SET recipient = phone WHERE recipient IS NULL"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_observations_recipient ON observations (recipient)"
        )
    log.info("Migrated observations: added recipient.")


def _migrate_new_columns(bind: Engine) -> None:
    """
    Add the nullable columns newer than a table (NULL for existing rows).

    Reach: subscriptions.max_drive_minutes and alert_log.site_id.  A member's
    email change: recipients.pending_* and recipients.undo_*.  A member's report
    away from their subscriptions: observations.place, and the clouds they saw:
    observations.clouds.  A member's photo of
    a night: observations.photo, and sharing it: observations.photo_public_at,
    recipients.photo_terms_at and recipients.barred_at.  A place a member took
    off their page: subscriptions.removed_at.  Alerts from sightings nearby:
    subscriptions.sighting_km and alert_log.seen_km.  The link that stops the
    alert emails: recipients.unsubscribe_token.  What became of a send:
    alert_log.delivery_status and alert_log.delivery_error.  Notifications
    from the site: subscriptions.notify (on for existing rows),
    alert_log.push_key and alert_log.push_shown_at.  Its counterpart for the
    mail: subscriptions.email (on for existing rows too).  What a member
    calls a place: subscriptions.nickname.
    """
    added = []
    for table, column, ddl in (
        ("subscriptions", "max_drive_minutes", "INTEGER"),
        ("alert_log", "site_id", "INTEGER REFERENCES reach_sites (id)"),
        ("recipients", "pending_address", "VARCHAR"),
        ("recipients", "pending_token", "VARCHAR"),
        ("recipients", "pending_expires_at", "DATETIME"),
        ("recipients", "undo_address", "VARCHAR"),
        ("recipients", "undo_token", "VARCHAR"),
        ("recipients", "undo_expires_at", "DATETIME"),
        ("observations", "place", "VARCHAR"),
        ("observations", "clouds", "VARCHAR"),
        ("observations", "photo", "VARCHAR"),
        ("observations", "photo_public_at", "DATETIME"),
        ("recipients", "photo_terms_at", "DATETIME"),
        ("recipients", "barred_at", "DATETIME"),
        ("subscriptions", "removed_at", "DATETIME"),
        ("subscriptions", "sighting_km", "INTEGER"),
        ("alert_log", "seen_km", "FLOAT"),
        ("recipients", "unsubscribe_token", "VARCHAR"),
        ("alert_log", "delivery_status", "VARCHAR"),
        ("alert_log", "delivery_error", "VARCHAR"),
        # Not NULL for the places that are there: the switch starts on.
        ("subscriptions", "notify", "BOOLEAN DEFAULT 1"),
        ("subscriptions", "email", "BOOLEAN DEFAULT 1"),
        ("subscriptions", "nickname", "VARCHAR"),
        ("alert_log", "push_key", "VARCHAR"),
        ("alert_log", "push_shown_at", "DATETIME"),
    ):
        cols = _columns(bind, table)
        if cols is None or column in cols:
            continue
        with bind.begin() as conn:
            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        added.append(f"{table}.{column}")
    if added:
        log.info("Migrated: added %s.", ", ".join(added))


def _migrate_alert_log_index(bind: Engine) -> None:
    """
    Add the (subscription_id, checked_at) index and the one on push_key.

    create_all skips existing tables.  After the new columns: push_key is one.
    """
    if _columns(bind, "alert_log") is None:
        return
    with bind.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_alert_log_subscription_checked "
            "ON alert_log (subscription_id, checked_at)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_alert_log_push_key ON alert_log (push_key)"
        )


def _migrate_unsubscribe_index(bind: Engine) -> None:
    """Make recipients.unsubscribe_token unique; ALTER TABLE cannot add a UNIQUE column."""
    if _columns(bind, "recipients") is None:
        return
    with bind.begin() as conn:
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_recipients_unsubscribe_token "
            "ON recipients (unsubscribe_token)"
        )


def _migrate_recipients(bind: Engine) -> None:
    """
    Add subscriptions.recipient_id and give every subscription its Recipient.

    One ``recipients`` row per distinct (channel, recipient).  Only rows with
    no ``recipient_id`` are touched, so a second run changes nothing and a
    subscription added without one is picked up at the next start.
    """
    cols = _columns(bind, "subscriptions")
    if cols is None:
        return
    cast(Table, Recipient.__table__).create(bind, checkfirst=True)
    with bind.begin() as conn:
        if "recipient_id" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN recipient_id INTEGER "
                "REFERENCES recipients (id)"
            )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_subscriptions_recipient_id "
            "ON subscriptions (recipient_id)"
        )
        pairs = conn.exec_driver_sql(
            "SELECT DISTINCT channel, recipient FROM subscriptions "
            "WHERE recipient_id IS NULL"
        ).all()
        for channel, address in pairs:
            found = conn.exec_driver_sql(
                "SELECT id FROM recipients WHERE channel = ? AND address = ?",
                (channel, address),
            ).scalar()
            if found is None:
                found = conn.exec_driver_sql(
                    "INSERT INTO recipients (channel, address, manage_token, created_at) "
                    "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                    (channel, address, new_token()),
                ).lastrowid
            conn.exec_driver_sql(
                "UPDATE subscriptions SET recipient_id = ? "
                "WHERE channel = ? AND recipient = ? AND recipient_id IS NULL",
                (found, channel, address),
            )
    if pairs:
        log.info("Migrated subscriptions: %d recipient(s) linked.", len(pairs))


def _migrate_sign_in_code(bind: Engine) -> None:
    """
    Add recipients.signin_*, and that once give every recipient a new token.

    Until this step the token was mailed as a link that never expired, so a
    copy sits in every sign-in mail sent so far.  Replacing the tokens makes
    those mails useless; each member signs in again, with a code.

    The tokens go first and ``signin_tries`` last, and its presence is what
    says the step is done.  sqlite3 opens the transaction at the first UPDATE
    and the ALTERs join it, so with any recipient a failure undoes all of it;
    and whatever a failure does leave behind, the next start replaces the
    tokens again and adds the columns that are missing.
    """
    cols = _columns(bind, "recipients")
    if cols is None or "signin_tries" in cols:
        return
    with bind.begin() as conn:
        ids = conn.exec_driver_sql("SELECT id FROM recipients").scalars().all()
        for row_id in ids:
            conn.exec_driver_sql(
                "UPDATE recipients SET manage_token = ? WHERE id = ?",
                (new_token(), row_id),
            )
        for column, ddl in (
            ("signin_code", "VARCHAR"),
            ("signin_expires_at", "DATETIME"),
            ("signin_tries", "INTEGER"),
        ):
            if column not in cols:
                conn.exec_driver_sql(
                    f"ALTER TABLE recipients ADD COLUMN {column} {ddl}"
                )
    log.info(
        "Migrated recipients: sign-in codes added, %d sign-in token(s) replaced.",
        len(ids),
    )


def _migrate(bind: Engine) -> None:
    _migrate_subscription_channel(bind)
    _migrate_observation_recipient(bind)
    _migrate_new_columns(bind)
    _migrate_alert_log_index(bind)
    _migrate_unsubscribe_index(bind)
    _migrate_recipients(bind)
    _migrate_sign_in_code(bind)


def init_db(bind: Engine | None = None) -> None:
    """Migrate existing tables, then create any that don't exist yet."""
    bind = bind or engine
    if bind.dialect.name == "sqlite":
        # WAL: page reads (admin, replies) do not wait on the check cycle's
        # writes.  The mode is stored in the file, so setting it here is enough.
        # It adds aurora.db-wal and -shm next to the database: back up with
        # `sqlite3 aurora.db ".backup ..."` or copy all three files.
        with bind.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    _migrate(bind)
    Base.metadata.create_all(bind=bind)


def get_db():
    """FastAPI dependency that yields a database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
