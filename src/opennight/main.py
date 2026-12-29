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
subscription their conditions (``backfill.pending_job``).
"""

import argparse
import datetime as dt
import logging
from contextlib import asynccontextmanager

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI
from fastapi.security import HTTPBasicCredentials

from opennight import backfill, channels, cycle, photos
from opennight.channels import inbox
from opennight.config import settings
from opennight.db import init_db
from opennight.geocoding import init_cache
from opennight.private import admin, json_api, member
from opennight.public import api

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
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
    for channel, enabled in channels.enabled_channels().items():
        if not enabled:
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
    yield
    scheduler.shutdown(wait=False)
    log.info("Scheduler stopped.")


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
        "opennight.main:app", host=settings.host, port=settings.port, reload=False
    )


if __name__ == "__main__":
    start()
