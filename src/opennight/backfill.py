"""
Backfill ground-truth observations with reconstructed conditions.

Turns a CSV of sightings (see data/observations_template.csv) into labelled
``Observation`` rows the calibration fit can train on.  Because these are
historical — the alert server wasn't running then — there is no logged snapshot,
so we *reconstruct* the factor vector for each observation's time and place from
reanalysis and store it as a (``backfilled``) ``AlertLog`` the observation links to.

It reconstructs the atmospheric/visibility and static factors:

  cloud (ERA5 archive) · PWV · AOD (CAMS archive) · elevation · poleward horizon
  · Bortle · moon

and the space weather: archived Kp, and a Kp-driven oval model in place of
OVATION, which isn't archived (``kp_oval.py``).  A CSV row whose cloud
or Kp the archives cannot give is not stored: run the import again later.  Nor
is one made in daylight, which the fit has no feature for.

CSV columns: observed_at_local, lat, lon, place, saw, intensity, notes.  Local
time is resolved to UTC using the time zone at the coordinate.

A report made on the member page at a place the server does not check is in
the same position: it is stored without a snapshot and gets a reconstructed
one once the archives hold that night.  The server does that once a day
(``pending_job``); ``--pending`` does it now.

Usage::

    uv run opennight import [path/to/observations.csv]
    uv run opennight import --pending
"""

import argparse
import asyncio
import csv
import datetime as dt
import logging
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from opennight import geometry, kp_oval, photos
from opennight.config import settings
from opennight.db import AlertLog, Observation, SessionLocal, init_db
from opennight.factors.aod import fetch_aod_archive
from opennight.factors.kp import fetch_kp_archive
from opennight.factors.light_pollution import fetch_light_pollution
from opennight.factors.moon import fetch_moon
from opennight.factors.terrain import fetch_terrain
from opennight.factors.weather import fetch_weather_archive
from opennight.geocoding import geocode
from opennight.score import _darkness, sightline_cloud_cover

log = logging.getLogger(__name__)

_DEFAULT_CSV = Path("data/observations.csv")
# Each report costs four archive requests, and a member can file many.
_PER_DAILY_RUN = 100
_YES = {"y", "yes", "true", "1"}
_NO = {"n", "no", "false", "0"}


@dataclass
class ObsRow:
    observed_at_local: str
    lat: float | None
    lon: float | None
    place: str | None
    saw: bool
    intensity: int | None
    notes: str | None


def _norm_header(h: str) -> str:
    """
    First word of a header, lowercased — so 'intensity (0-3)' matches 'intensity'.

    Lets the CSV/sheet header carry an inline legend (e.g. 'saw (y/n)') without
    breaking the importer.
    """
    return (h or "").strip().lower().split(" ")[0]


def parse_csv(path: Path) -> list[ObsRow]:
    """
    Parse the observations CSV into rows.

    Skips blank lines and '#' comment lines (so a legend can sit above the header),
    normalises headers to their leading word (so inline legends are allowed), and
    skips the template's EXAMPLE rows.  A row with a number that cannot be read
    is left out, with a line that says which.
    """
    # utf-8-sig: Excel's "CSV UTF-8" starts the file with a byte-order mark.
    with path.open(newline="", encoding="utf-8-sig") as fh:
        lines = [ln for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]

    rows: list[ObsRow] = []
    # A spreadsheet program saves a comment that holds a comma or a quote in
    # quotes, so its line starts with '"': it is a comment by its first cell.
    reader = (
        record
        for record in csv.reader(lines)
        if not "".join(record[:1]).lstrip().startswith("#")
    )
    try:
        header = [_norm_header(h) for h in next(reader)]
    except StopIteration:
        return rows

    for record in reader:
        rec = dict(zip(header, record, strict=False))
        saw_str = (rec.get("saw") or "").strip().lower()
        when = (rec.get("observed_at_local") or "").strip()
        notes = (rec.get("notes") or "").strip()
        # The template's rows start with it; a real note may hold the word.
        example = notes.upper().startswith("EXAMPLE ROW")
        if not when or saw_str not in _YES | _NO or example:
            continue
        try:
            rows.append(
                ObsRow(
                    observed_at_local=when,
                    lat=_to_float(rec.get("lat")),
                    lon=_to_float(rec.get("lon")),
                    place=(rec.get("place") or "").strip() or None,
                    saw=saw_str in _YES,
                    intensity=_to_int(rec.get("intensity")),
                    notes=notes or None,
                )
            )
        # Keep going on a bad row, as run() does.  OverflowError: int(float("inf")).
        except (ValueError, OverflowError) as exc:
            print(f"  ERROR on {when}: {type(exc).__name__}: {exc}")
    return rows


def _to_float(v: str | None) -> float | None:
    v = (v or "").strip()
    return float(v) if v else None


def _to_int(v: str | None) -> int | None:
    v = (v or "").strip()
    return int(float(v)) if v else None


# timezonefinder loads a data file on init; build one lazily and reuse it.
_tf = None


def _resolve_latlon(row: ObsRow) -> tuple[float, float]:
    if row.lat is not None and row.lon is not None:
        return row.lat, row.lon
    if row.place:
        return geocode(row.place)
    raise ValueError("row has neither lat/lon nor a geocodable place")


def resolve_utc(local_str: str, lat: float, lon: float) -> dt.datetime:
    """Convert a local wall-clock 'YYYY-MM-DD HH:MM' to naive UTC via the site's tz."""
    global _tf
    if _tf is None:
        from timezonefinder import TimezoneFinder

        _tf = TimezoneFinder()
    naive_local = dt.datetime.strptime(local_str.strip(), "%Y-%m-%d %H:%M")
    tzname = _tf.timezone_at(lat=lat, lng=lon) or "UTC"
    aware = naive_local.replace(tzinfo=ZoneInfo(tzname))
    return aware.astimezone(dt.UTC).replace(tzinfo=None)


async def reconstruct_factors(
    client: httpx.AsyncClient, lat: float, lon: float, when: dt.datetime
) -> dict:
    """
    Reconstruct all factors at (lat, lon, when) from reanalysis + Kp archive.

    Space weather (ovation_prob, kp_index) comes from the archived-Kp oval model
    (opennight.kp_oval); kp_index is the higher of the Kp at *when* and of the
    3-hour block before it, as the live value is.  ValueError without a Kp: the fit reads a missing one
    as "the aurora was fully there".
    """
    weather, aod, terrain, kp, kp_before = await asyncio.gather(
        fetch_weather_archive(client, lat, lon, when),
        fetch_aod_archive(client, lat, lon, when),
        fetch_terrain(client, lat, lon),
        fetch_kp_archive(client, when),
        fetch_kp_archive(client, when - dt.timedelta(hours=3)),
    )
    if kp is None or kp_before is None:
        raise ValueError("the Kp archive did not answer")
    moon = fetch_moon(when, lat, lon)
    lp = fetch_light_pollution(lat, lon)

    # Space weather: model the oval from Kp and project it through the same
    # geometry the live OVATION sampler uses.
    height_m = settings.aurora_emission_km * 1000.0
    profile = kp_oval.modeled_poleward_profile(
        lat, lon, kp, geometry.sample_distances(height_m)
    )
    ovation_prob, aurora_elev = geometry.visible_aurora(
        profile, terrain.horizon_deg, height_m
    )

    # Effective opaque cloud along the line of sight to the aurora (its
    # reconstructed elevation) — the same layer model live scoring uses.
    effective_cloud = sightline_cloud_cover(
        weather.overhead_layers, weather.poleward_layers, aurora_elev
    )
    return {
        "cloud_cover": effective_cloud,
        "pwv_mm": weather.pwv_mm,
        "aod": aod.aod,
        "elevation_m": terrain.elevation_m,
        "horizon_deg": terrain.horizon_deg,
        "moon_illumination": moon.effective_illumination,
        "bortle": lp.bortle,
        "ovation_prob": ovation_prob,
        # As a live check logs it: no lower than the 3-hour block before
        # (factors.kp).  The oval above is modelled from this block's own Kp.
        "kp_index": max(kp, kp_before),
    }


def _already_imported(db, when: dt.datetime, lat: float, lon: float) -> bool:
    return (
        db.query(Observation)
        .filter(
            Observation.source == "backfill",
            Observation.observed_at == when,
            Observation.lat == lat,
            Observation.lon == lon,
        )
        .first()
        is not None
    )


def _reconstructed(db, when: dt.datetime, factors: dict) -> AlertLog:
    """Add the backfilled snapshot of *factors* and give it its id."""
    snapshot = AlertLog(
        checked_at=when,
        backfilled=True,
        visibility_score=None,
        alerted=False,
        **factors,
    )
    db.add(snapshot)
    db.flush()
    return snapshot


async def link_pending(
    db, client: httpx.AsyncClient, limit: int | None = None
) -> list[str]:
    """
    Reconstruct the conditions of every observation that waits for them.

    Those are the ones with coordinates and no snapshot: reports at a place the
    server was not checking.  One the weather or the Kp archive cannot answer
    yet (they run days behind) stays as it is for the next run, and so does
    one made in daylight, which the fit has no feature for (``POST /report``
    takes any time).  Returns a line per report, for at most *limit* of them,
    oldest first.
    """
    waiting = (
        db.query(Observation.id)
        .filter(
            Observation.alert_log_id.is_(None),
            Observation.lat.is_not(None),
            Observation.lon.is_not(None),
        )
        .order_by(Observation.id)
        .limit(limit)
        .all()
    )
    lines = []
    for (obs_id,) in waiting:
        obs = db.get(Observation, obs_id)
        if obs is None:
            continue  # its member deleted it during an earlier look-up
        which = f"no. {obs_id}, {obs.observed_at:%Y-%m-%d %H:%M} UTC"
        if _darkness(obs.lat, obs.lon, obs.observed_at) == 0:
            lines.append(f"left out (the sun was up): {which}")
            continue
        try:
            asked = (obs.lat, obs.lon, obs.observed_at)
            factors = await reconstruct_factors(client, *asked)
            snapshot = _reconstructed(db, obs.observed_at, factors)
            # Its member may have moved or deleted the report meanwhile: one
            # statement checks and links, so nothing can come in between.
            linked = (
                db.query(Observation)
                .filter(
                    Observation.id == obs_id,
                    Observation.lat == asked[0],
                    Observation.lon == asked[1],
                    Observation.observed_at == asked[2],
                    Observation.alert_log_id.is_(None),
                )
                .update({"alert_log_id": snapshot.id}, synchronize_session=False)
            )
            if not linked:
                raise ValueError("the report was changed")
            db.commit()
        except Exception as exc:  # keep going; most often the archive lags
            db.rollback()
            # An HTTP error's own text holds the URL, with the coordinates.
            why = (
                f"HTTP {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError)
                else exc
            )
            lines.append(f"still waiting: {which}: {type(exc).__name__}: {why}")
            continue
        lines.append(f"linked: {which}")
    return lines


async def import_row(db, client: httpx.AsyncClient, row: ObsRow) -> str:
    """Reconstruct and store one observation; returns a status string."""
    lat, lon = _resolve_latlon(row)
    when = resolve_utc(row.observed_at_local, lat, lon)
    if _darkness(lat, lon, when) == 0:
        raise ValueError("the sun was up")

    if _already_imported(db, when, lat, lon):
        return f"skip (already imported): {row.observed_at_local} @ {lat:.3f},{lon:.3f}"

    factors = await reconstruct_factors(client, lat, lon, when)
    snapshot = _reconstructed(db, when, factors)
    db.add(
        Observation(
            observed_at=when,
            saw_aurora=row.saw,
            intensity=row.intensity,
            source="backfill",
            note=row.notes,
            lat=lat,
            lon=lon,
            alert_log_id=snapshot.id,
        )
    )
    db.commit()
    seen = "SAW" if row.saw else "none"
    return (
        f"imported [{seen}] {row.observed_at_local} @ {lat:.3f},{lon:.3f}  "
        f"aurora={factors['ovation_prob']:.0f}% Kp={factors['kp_index']} cloud={factors['cloud_cover']:.0f}% "
        f"moon={factors['moon_illumination']:.2f}"
    )


async def run(path: Path) -> None:
    rows = parse_csv(path)
    print(f"Parsed {len(rows)} observation(s) from {path}.")
    init_db()
    db = SessionLocal()
    imported = 0
    try:
        async with httpx.AsyncClient() as client:
            for row in rows:
                try:
                    status = await import_row(db, client, row)
                    print(f"  {status}")
                    imported += status.startswith("imported")
                except Exception as exc:  # keep going on a bad row
                    db.rollback()
                    print(
                        f"  ERROR on {row.observed_at_local}: {type(exc).__name__}: {exc}"
                    )
    finally:
        db.close()
    print(f"Done. {imported} new observation(s) imported.")


async def pending_job() -> None:
    """Scheduler entry point: the server's daily ``--pending``, logged."""
    db = SessionLocal()
    try:
        async with httpx.AsyncClient() as client:
            # shortcut: oldest first, so 100 reports that never link (daylight
            # ones from POST /report) hold up the rest; then count the limit
            # over the reports that reach the archives.
            lines = await link_pending(db, client, limit=_PER_DAILY_RUN)
    except Exception:  # never the scheduler's problem
        log.exception("Looking up the sky for waiting reports failed.")
        return
    finally:
        db.close()
    for line in lines:
        log.info("Waiting report %s", line)
    # A shared photo's report may have its Kp now, or a corrected answer.
    await asyncio.to_thread(photos.refresh)


async def run_pending() -> None:
    init_db()
    db = SessionLocal()
    try:
        async with httpx.AsyncClient() as client:
            lines = await link_pending(db, client)
    finally:
        db.close()
    for line in lines:
        print(f"  {line}")
    linked = sum(line.startswith("linked") for line in lines)
    print(f"Done. {linked} of {len(lines)} waiting report(s) linked.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="opennight import", description="Backfill observations from a CSV."
    )
    parser.add_argument(
        "csv",
        nargs="?",
        default=str(_DEFAULT_CSV),
        help=f"Path to the observations CSV (default: {_DEFAULT_CSV}).",
    )
    parser.add_argument(
        "--pending",
        action="store_true",
        help="Instead of a CSV: reconstruct the conditions of the stored reports "
        "that have a place but no snapshot yet.",
    )
    args = parser.parse_args(argv)
    asyncio.run(run_pending() if args.pending else run(Path(args.csv)))


if __name__ == "__main__":
    main()
