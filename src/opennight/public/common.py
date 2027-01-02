"""
What the public, admin and member pages share.

The public pages import this, so it never imports the database.
"""

from __future__ import annotations

import collections
import ipaddress
import logging
import time
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel

from opennight.geocoding import PlusCodeError, geocode

STATIC_DIR = Path(__file__).parent / "static"

# For the HTML pages.  Everything they load: their own files, Leaflet from
# unpkg (pinned by SRI in the markup), OpenStreetMap tiles and Environment
# Canada's cloud tiles.  No inline script
# or style attribute is allowed, so the pages must not grow one (tested).
# Leaflet positions elements through the CSSOM, which style-src does not govern.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' https://unpkg.com",
        "style-src 'self' https://unpkg.com",
        "img-src 'self' data: https://tile.openstreetmap.org https://unpkg.com"
        " https://geo.weather.gc.ca",
        "connect-src 'self'",
        # The service worker that shows notifications (static/sw.js); without
        # this line unpkg.com would do too, through script-src.
        "worker-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)


class CalibrationOut(BaseModel):
    active: bool
    """True when scores are fitted probabilities; False = hand-tuned heuristic."""
    n_samples: int | None = None
    n_positive: int | None = None
    trained_at: str | None = None


def calibration_out(request: Request) -> CalibrationOut:
    cal = request.app.state.checker.calibration
    if cal is None:
        return CalibrationOut(active=False)
    return CalibrationOut(
        active=True,
        n_samples=cal.n_samples,
        n_positive=cal.n_positive,
        trained_at=cal.trained_at,
    )


def visitor(request: Request) -> str | None:
    """
    Who a request counts for in a Budget: its address on the internet.

    An IPv6 line has at least a /64 to itself, so that counts as one; a line with
    more of them counts as several.  None for an
    address that is not on the internet: behind a proxy the server does not trust
    it is the proxy's, and everyone would share one visitor's part.
    """
    try:
        ip = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    if not ip.is_global:
        return None
    if ip.version == 6:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


class Budget:
    """
    A whole-server cap on upstream work: at most N a minute and M a day.

    Shared by every visitor on purpose: it protects this server's allowance with
    the upstream APIs, which a per-visitor limit would not (visitors are cheap
    to fake).  *per_visitor* is how much of the day one of them can take, so
    that a single script does not use it up for everyone.
    shortcut: in memory, so it resets on restart and assumes one process; fine for one uvicorn worker.
    """

    def __init__(
        self, per_minute: int, per_day: int, per_visitor: int | None = None
    ) -> None:
        self.per_minute, self.per_day = per_minute, per_day
        self.per_visitor = per_visitor
        self._calls: collections.deque[tuple[float, str | None]] = collections.deque()

    def take(self, now: float | None = None, who: str | None = None) -> int | None:
        """Reserve one call for *who* (visitor()).  None if allowed, else the seconds to wait."""
        now = time.monotonic() if now is None else now
        while self._calls and now - self._calls[0][0] > 86_400:
            self._calls.popleft()
        if len(self._calls) >= self.per_day:
            return int(86_400 - (now - self._calls[0][0])) + 1
        # The calls are in order of time: a full minute shows in the newest few,
        # so a refusal does not read the whole day.
        if len(self._calls) >= self.per_minute:
            first = self._calls[-self.per_minute][0]
            if now - first < 60.0:
                return int(60.0 - (now - first)) + 1
        if self.per_visitor is not None and who is not None:
            # A copy, made in one step: another thread may add to it meanwhile.
            own = [t for t, caller in list(self._calls) if caller == who]
            if len(own) >= self.per_visitor:
                return int(86_400 - (now - own[0])) + 1
        self._calls.append((now, who))
        return None


def too_many(wait: int, what: str) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"Too many {what} right now. Try again later.",
        headers={"Retry-After": str(wait)},
    )


def locate(place: str) -> tuple[float, float]:
    """Coordinates of a place someone typed; 422 when there is no such place."""
    not_found = HTTPException(
        status_code=422,
        detail="That place was not found: the map this search uses does not "
        "know every street. Try coordinates like 41.92,-112.71, a plus code "
        "from Google Maps like W7CR+22 Snowville, Utah, or a town nearby.",
        # Tells a page this 422 from the others: it then offers US addresses.
        headers={"X-Place": "not-found"},
    )
    if not place.strip():
        raise not_found
    try:
        return geocode(place)
    except PlusCodeError as exc:  # its text says what is wrong with the code
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except ValueError:
        raise not_found from None
    except Exception as exc:
        logging.getLogger(__name__).warning("Place search failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="The place search is unavailable right now. Coordinates "
            "like 41.92,-112.71 still work.",
        ) from exc
