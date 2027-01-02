"""
Pytest configuration: set required env vars before any aurora module is imported.

The Settings class validates Twilio credentials at instantiation.  In tests
we supply stub values here so the import succeeds without a real .env file.
"""

import os
import sqlite3

os.environ.setdefault("TWILIO_ACCOUNT_SID", "ACtest00000000000000000000000000000")
os.environ.setdefault("TWILIO_AUTH_TOKEN", "test_auth_token")
os.environ.setdefault("TWILIO_FROM_NUMBER", "+10000000000")
# Never let a test reach Garmin's real endpoint, and keep inReach/IMAP/ntfy off
# unless a test turns them on with its own Settings.  Set them to "" rather than
# unsetting: Settings also reads the real .env, and an env var beats the file, so
# a developer's live SMTP/IMAP credentials never reach a test.
os.environ["INREACH_BASE_URL"] = "http://127.0.0.1:9"
for _var in (
    "INREACH_REPLY_ADDRESS",
    "IMAP_HOST",
    "IMAP_USER",
    "IMAP_PASSWORD",
    "NTFY_URL",
    "SMTP_HOST",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_FROM",
    "ADMIN_PASSWORD",
    "PUBLIC_BASE_URL",
    "VAPID_PRIVATE_KEY",
    "VAPID_PUBLIC_KEY",
    "VAPID_SUBJECT",
):
    os.environ[_var] = ""
# Webhook tests post unsigned forms; test_only_twilio_signed_requests_are_accepted turns it on.
os.environ["TWILIO_VALIDATE_SIGNATURE"] = "false"
# No road lookups unless a test sets settings.osrm_url.
os.environ["OSRM_URL"] = ""

import pytest  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


@pytest.fixture(autouse=True)
def _offline_open_meteo(monkeypatch, tmp_path):
    """
    Tests are offline: a real HTTP transport fails at once.

    MockTransport is unaffected.  The shared Open-Meteo limiter and forecast cache
    start empty with no per-minute cap, and place searches have no gap between
    them (the pacing tests set their own).
    """
    import httpx

    from opennight import channels, geocoding, openmeteo, roads
    from opennight.factors import kp, kp_outlook, ovation, solar_wind
    from opennight.public import grid

    async def _refuse(self, request):
        raise httpx.ConnectError("network is disabled in tests", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _refuse)

    # The push library has its own HTTP client: a test that turns notifications
    # on gives the notifier its own fake.
    def _no_push(**_):
        raise AssertionError("A test tried to reach a push service.")

    monkeypatch.setattr(channels.get_notifier("push"), "post", _no_push)
    monkeypatch.setattr(openmeteo, "COST_PER_MINUTE", 10**9)
    monkeypatch.setattr(roads, "_PAUSE_S", 0.0)
    # The map a server keeps for its next start is each test's own.
    monkeypatch.setattr(grid, "_KEPT_PATH", tmp_path / "grid_kept.json")
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 0)
    # A NOAA feed that fails is not asked again for a minute: not into the next test.
    for module in (ovation, kp, kp_outlook, solar_wind):
        monkeypatch.setattr(module, "_retry_at", None)
    monkeypatch.setattr(kp_outlook, "_days_retry_at", None)
    monkeypatch.setattr(solar_wind, "_watch_retry_at", None)
    openmeteo.reset()
    roads.reset()
    yield
    openmeteo.reset()
    roads.reset()


@pytest.fixture()
def memory_db():
    """A fresh in-memory SQLite session with every table created."""
    from opennight.db import Base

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


@pytest.fixture()
def locked(memory_db):
    """Make the next write that starts with the given SQL fail, as a locked database does."""
    engine, waiting = memory_db.get_bind(), []

    def refuse(conn, cursor, statement, parameters, context, executemany):
        if waiting and statement.startswith(waiting[0]):
            waiting.pop()
            raise sqlite3.OperationalError("database is locked")

    event.listen(engine, "before_cursor_execute", refuse)
    yield waiting.append
    event.remove(engine, "before_cursor_execute", refuse)


@pytest.fixture()
def api(memory_db, monkeypatch):
    """A TestClient on the app, bound to memory_db, with no scheduler or geocode cache."""
    from fastapi.testclient import TestClient

    import opennight.main as main
    from opennight.db import get_db
    from opennight.private import json_api

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "init_cache", lambda: None)
    monkeypatch.setattr(main.scheduler, "start", lambda: None)
    monkeypatch.setattr(main.scheduler, "shutdown", lambda **_: None)

    def _db():
        yield memory_db

    main.app.dependency_overrides[get_db] = _db
    # /sms/inbound opens its own session via get_db() rather than Depends.
    monkeypatch.setattr(json_api, "get_db", _db)
    try:
        with TestClient(main.app) as client:
            yield client
    finally:
        main.app.dependency_overrides.clear()


@pytest.fixture()
def admin_auth(monkeypatch):
    """Set the admin password, and return the credentials for the private JSON API."""
    from opennight.config import settings

    monkeypatch.setattr(settings, "admin_password", "a password for the tests")
    return ("admin", settings.admin_password)


@pytest.fixture()
def as_host(api, admin_auth):
    """Send the admin password with every request of *api*."""
    api.auth = admin_auth
