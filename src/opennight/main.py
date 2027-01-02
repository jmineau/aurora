"""
OpenNight – FastAPI application entry point.

Builds the app from its routers and runs the background jobs:

    private/json_api.py  the private JSON API, its OpenAPI pages and the Twilio webhook
    public/api.py        GET / (public dashboard) and the JSON under /api/public/
    private/admin.py     GET /admin (off unless ADMIN_PASSWORD or ADMIN_EMAIL is set)
    private/member.py    GET /account and /account/observations (off unless PUBLIC_BASE_URL is set)
    GET /health          scheduler, channel and calibration status (here)

The APScheduler background job fires every CHECK_INTERVAL_MINUTES and runs the
check cycle (``cycle.py``).  With IMAP configured a second job polls the aurora
mailbox (``inbox.py``).  Once a day another gives reports made away from any
subscription their conditions (``backfill.pending_job``), and another reads the
comets' orbits from JPL (``public/comets.py``).  A last one reads the solar wind just
before 00 UTC, when NOAA empties its file of the aurora's power (``factors/solar_wind.py``).
"""

import argparse
import datetime as dt
import logging
import re
from contextlib import asynccontextmanager

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasicCredentials
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from opennight import backfill, channels, cycle, photos
from opennight.channels import inbox
from opennight.config import settings
from opennight.db import init_db
from opennight.factors import solar_wind
from opennight.geocoding import init_cache
from opennight.private import admin, json_api, member
from opennight.public import api, comets, grid


class PrivateFormatter(logging.Formatter):
    """
    Log lines without what people typed, where they are, or how to reach them.

    It reads the finished line, so it also covers the text of an error, which
    often holds the address asked for with every coordinate in it.  A place or
    a token in plain words it cannot know: no log call may pass one.
    """

    # What follows a "?" in an address, and the paths that end in a token or
    # a recipient (the member's own end in the number of a place, which stays).
    _QUERY = re.compile(r"(\?|/unsubscribe/|/subscriptions/(?!\d+\s))\S+")
    # An email address, a phone number, or the id of an inReach conversation.
    # The look-behind and the limit (RFC 5321's) keep the search of a very
    # long word short.
    _RECIPIENT = re.compile(
        r"(?<![\w.+%-])[\w.+%-][\w.+%'-]{0,63}@[\w.-]+"
        r"|\+\d{7,15}\b"
        r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
        re.IGNORECASE,
    )

    def format(self, record: logging.LogRecord) -> str:
        line = self._QUERY.sub(r"\1...", super().format(record))
        return self._RECIPIENT.sub(lambda m: channels.mask_recipient(m[0]), line)


_handler = logging.StreamHandler()
_handler.setFormatter(
    PrivateFormatter("%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")
)
logging.basicConfig(level=logging.INFO, handlers=[_handler])
# A line for every request it makes, with the address: a road lookup has the
# coordinates in its path.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()


# ── App lifespan (startup / shutdown) ─────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the database, geocode cache, and background scheduler."""
    init_db()
    init_cache()
    # If the last run stopped between a photo's row and the public list.
    photos.refresh()
    scheduler.add_job(
        cycle.check_all_subscriptions,
        "interval",
        minutes=settings.check_interval_minutes,
        id="aurora_check",
        replace_existing=True,
        # APScheduler skips a run that starts over 1 s late by default; a stalled
        # Pi would then lose a whole cycle.  Run late instead, missed runs as one.
        misfire_grace_time=None,
        coalesce=True,
        # The first check at start-up, not one interval later.
        next_run_time=dt.datetime.now(dt.UTC),
    )
    # Reports at places the server does not check get their conditions from the
    # archives, once a day at 12:00 by this machine's clock.
    scheduler.add_job(
        backfill.pending_job,
        "cron",
        hour=12,
        id="link_pending",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    # The comets' orbits, once a day.  The job runs more often so that a failed
    # download is tried again the same day; it asks only when its copy is old.
    scheduler.add_job(
        comets.refresh_job,
        "interval",
        hours=3,
        id="comets",
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=None,
        coalesce=True,
        next_run_time=dt.datetime.now(dt.UTC),
    )
    # Before NOAA's file of the aurora's power starts anew at 00 UTC; twice, in case one fails.
    scheduler.add_job(
        solar_wind.refresh_job,
        "cron",
        hour=23,
        minute="53,58",
        timezone="UTC",
        id="solar_wind",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    if settings.imap_enabled:
        scheduler.add_job(
            inbox.poll_job,
            "interval",
            seconds=settings.imap_poll_seconds,
            id="imap_poll",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    log.info(
        "OpenNight started – checking every %d min.",
        settings.check_interval_minutes,
    )
    cal = cycle.checker.calibration
    if cal is not None:
        log.info(
            "Loaded calibration (n=%d, positives=%d) – scoring on P(saw).",
            cal.n_samples,
            cal.n_positive,
        )
    if settings.twilio_account_sid and not settings.sms_enabled:
        log.warning(
            "TWILIO_FROM_NUMBER is not a phone number like +12125551234: "
            "no text can be sent from it."
        )
    for channel, enabled in channels.enabled_channels().items():
        # Not for notifications from the site: without their keys nothing is
        # logged in their place, the alert goes as the email alone.
        if not enabled and channel != channels.PushNotifier.channel:
            log.warning(
                "Channel %r not configured – collect-only: alerts are logged, not sent.",
                channel,
            )
    if settings.imap_enabled:
        log.info(
            "Polling mailbox %s every %d s.",
            settings.imap_user,
            settings.imap_poll_seconds,
        )
    # The map of the last run, until this one has built its own.
    grid.restore()
    yield
    scheduler.shutdown(wait=False)
    log.info("Scheduler stopped.")
    grid.keep()


app = FastAPI(
    title="OpenNight",
    version="1.0.0",
    description=(
        "Alerts subscribers (SMS or Garmin inReach) when aurora viewing conditions are favourable "
        "based on OVATION, cloud cover, AOD, Kp, moon phase, light pollution, "
        "terrain, and precipitable water vapour."
    ),
    lifespan=lifespan,
    # The OpenAPI pages are served below, on the guarded router in json_api.py.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Every body but a photo is a short form.  FastAPI reads and parses a body on
# the event loop before the route is asked, so a large one would hold up
# every other request.  A photo has its own limit (member._photo_body).
_BODY_BYTES = 64_000
_PHOTO_PATH = re.compile(r"/api/member/observations/\d+/photo")


class BodyLimit:
    """Answer 413 once a body that is read passes ``_BODY_BYTES``, however it is sent."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # No GET here takes a body, and a file answer reads on to see the client
        # leave: a 413 raised from there would cut the file off.
        if (
            scope["type"] != "http"
            or scope["method"] in ("GET", "HEAD")
            or _PHOTO_PATH.fullmatch(scope["path"])
        ):
            await self.app(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > _BODY_BYTES:
                    # FastAPI passes this on from where it reads the body.
                    raise HTTPException(
                        status_code=413, detail="That request is too large."
                    )
            return message

        await self.app(scope, counted, send)


app.add_middleware(BodyLimit)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    """
    FastAPI's 422 answer without the rejected input.

    Its own answer sends the input back, converting it value by value on the
    event loop (a large one stops the server), and fails on a bare ``NaN``.
    """
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {"type": e["type"], "loc": e["loc"], "msg": e["msg"]}
                for e in exc.errors()
            ]
        },
    )


# Web front end: the public dashboard (/, /api/public/*), the admin page
# (/admin, /api/admin/*; 404 unless ADMIN_PASSWORD or ADMIN_EMAIL is set) and the member page
# (/account, /api/member/*; 404 unless PUBLIC_BASE_URL is set).  They reach the
# checker and scheduler through app.state rather than importing this module.
app.state.checker = cycle.checker
app.state.scheduler = scheduler
app.include_router(api.router)
app.include_router(admin.router)
app.include_router(admin.page)
app.include_router(member.unguarded)
app.include_router(member.router)
api.mount_static(app)
app.include_router(json_api.unguarded)
app.include_router(json_api.legacy)


@app.get("/health", summary="Server health and scheduler status.")
def health(credentials: HTTPBasicCredentials | None = Depends(admin.basic)):
    # With an admin password set, strangers learn only that the server is up.
    if settings.admin_enabled and not admin.is_admin(credentials):
        return {"status": "ok"}
    cal = cycle.checker.calibration
    return {
        "status": "ok",
        "scheduler_running": scheduler.running,
        "check_interval_minutes": settings.check_interval_minutes,
        # {channel: True if it really sends, False if collect-only (logs only)}
        "channels": channels.enabled_channels(),
        "mailbox_enabled": settings.imap_enabled,
        "ntfy_enabled": bool(settings.ntfy_url),
        "calibration": (
            {
                "active": True,
                "n_samples": cal.n_samples,
                "n_positive": cal.n_positive,
                "trained_at": cal.trained_at,
            }
            if cal is not None
            else {"active": False}
        ),
    }


# ── CLI entry point ────────────────────────────────────────────────────────────


def start(argv: list[str] | None = None) -> None:
    """Run the server (``opennight serve``)."""
    argparse.ArgumentParser(
        prog="opennight serve",
        description="Run the server. Its settings are environment variables or lines in .env.",
    ).parse_args(argv)
    uvicorn.run(
        "opennight.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        # Its own set-up would write the requests past PrivateFormatter.
        log_config=None,
    )


if __name__ == "__main__":
    start()
