"""
Members' photos of a night, and the ones they chose to show to everyone.

One photo is two files in ``PHOTO_DIR``: ``<name>.jpg`` and a small
``<name>_s.jpg``, both written by `clean`, which draws the picture again so
that nothing the camera wrote into the file is left.  A photo is private to
its member (``private/member.py``) until they share it.  Sharing adds no copy: it
puts the photo in ``public.json``, the list the public pages read instead of
the database.  The list gives the place as the centre of a square of about
50 km, never the place itself.

The host looks after the public ones from the command line:

    opennight photos list           the public photos, newest first
    opennight photos remove NAME    stop showing one (it stays its member's); the name
                                    is in its address, /api/public/photos/NAME.jpg
    opennight photos bar ADDRESS    close an address's account: its photos come down, its
                                    alerts stop, its browsers are signed out and no sign-in code is mailed
    opennight photos allow ADDRESS  open it again: it can ask for a sign-in code, and
                                    turns its alerts back on itself
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import secrets
import threading
from pathlib import Path

from PIL import Image, ImageOps
from sqlalchemy.orm import Session

from opennight.config import settings
from opennight.db import (
    AlertLog,
    Observation,
    Recipient,
    SessionLocal,
    Subscription,
    end_sign_ins,
    init_db,
    new_token,
    utcnow,
)
from opennight.messages import site_timezone

log = logging.getLogger(__name__)

# One change to the photo files or the public list at a time: each reads a
# row, writes files and then the list, and two at once would leave a file
# that no row names or a list that misses a photo.
# shortcut: one process, like Budget; a second worker needs a file lock.
lock = threading.Lock()

BLUR_KM = 50
_KM_PER_DEG = 111.195
# The long side of a photo and of its small picture, in pixels.
_SIDE = 2400
_SMALL_SIDE = 480
# A JPEG of a few MB can claim any size: refuse to unpack more than a phone takes.
_MAX_PIXELS = 60_000_000


def blur(lat: float, lon: float) -> tuple[float, float]:
    """Centre of the ~50 km square (*lat*, *lon*) is in: all a public photo says of its place."""
    step = BLUR_KM / _KM_PER_DEG
    lat_c = round(lat / step) * step
    # Squares of the same width in km at every latitude.
    lon_step = step / max(math.cos(math.radians(lat_c)), 0.01)
    lon_c = round(lon / lon_step) * lon_step
    # The centre of a square beside 180 degrees can lie past it.
    return round(lat_c, 3), round((lon_c + 180) % 360 - 180, 3)


def clean(data: bytes) -> tuple[bytes, bytes]:
    """
    Draw the picture in *data* again, as a JPEG and as a small JPEG.

    The new files have the pixels and nothing else: no place, time or camera,
    no second picture after the first.  Raises ValueError for anything that is
    not a picture of a sensible size.
    """
    try:
        # JPEG only: Pillow would hand other formats to decoders nobody needs here.
        with Image.open(io.BytesIO(data), formats=("JPEG",)) as picture:
            if picture.width * picture.height > _MAX_PIXELS:
                raise ValueError("too many pixels")
            # Unpack a large one at a half, a quarter or an eighth, still
            # above what is kept: far less memory and time on a small machine.
            shrink = max(picture.size) / _SIDE
            if shrink > 1:
                picture.draft(
                    "RGB",
                    (
                        math.ceil(picture.width / shrink),
                        math.ceil(picture.height / shrink),
                    ),
                )
            # Turn it upright before the note that says how is dropped.
            upright = ImageOps.exif_transpose(picture)
            if upright.mode != "RGB":
                upright = upright.convert("RGB")
    except ValueError:
        raise
    except Exception as exc:  # Pillow raises many kinds for a broken file
        raise ValueError("not a picture") from exc
    # Pillow writes some of what it read back out (a JPEG comment, for one).
    upright.info.clear()
    out = []
    for side, quality in ((_SIDE, 85), (_SMALL_SIDE, 80)):
        upright.thumbnail((side, side))  # shrinks in place, never enlarges
        buf = io.BytesIO()
        upright.save(buf, format="JPEG", quality=quality)
        out.append(buf.getvalue())
    return out[0], out[1]


def paths(folder: Path, name: str) -> tuple[Path, Path]:
    """Name the photo's file and its small picture's."""
    return folder / f"{name}.jpg", folder / f"{name}_s.jpg"


def store(folder: Path, data: bytes) -> str:
    """Write a cleaned photo's two files and return their new name."""
    big, small = clean(data)
    # hex: a name that cannot start with "-" and matches the public route.
    name = secrets.token_hex(16)
    try:
        for path, content in zip(paths(folder, name), (big, small), strict=True):
            path.write_bytes(content)
    except OSError:
        remove(folder, name)  # a full disk leaves part of a file
        raise
    return name


def remove(folder: Path, name: str) -> None:
    for path in paths(folder, name):
        path.unlink(missing_ok=True)


def write_public(db: Session, folder: Path) -> None:
    """
    Write ``public.json`` from the rows: every shared photo, newest first.

    Called after every change to a photo, and with `refresh` after what else
    changes a shared report: its member corrects it, a later answer replaces
    it (``observations.record_observation``), its sky is looked up
    (``backfill.link_pending``).  `refresh` also runs at the server's start.
    """
    rows = (
        db.query(Observation, Subscription, AlertLog)
        .outerjoin(Subscription, Observation.subscription_id == Subscription.id)
        .outerjoin(AlertLog, Observation.alert_log_id == AlertLog.id)
        .filter(
            Observation.photo.is_not(None), Observation.photo_public_at.is_not(None)
        )
        .order_by(Observation.observed_at.desc(), Observation.id.desc())
    )
    listed = []
    for obs, home, logged in rows:
        lat, lon = place_of(obs, home)
        if lat is None or lon is None:
            continue
        lat, lon = blur(lat, lon)
        listed.append(
            {
                "name": obs.photo,
                "observed_at": obs.observed_at.isoformat() + "Z",
                "lat": lat,
                "lon": lon,
                # Of the blurred place: the real one's could tell more about it.
                "timezone": site_timezone(lat, lon),
                "saw_aurora": obs.saw_aurora,
                "intensity": obs.intensity,
                "kp": logged.kp_index if logged else None,
            }
        )
    # Whole or not at all: a reader never sees half a list.
    target = folder / settings.public_photos.name
    part = target.with_name(target.name + ".part")
    part.write_text(json.dumps(listed))
    os.replace(part, target)


def refresh() -> None:
    """Write the public list again from the rows, if this server keeps photos."""
    if not settings.photo_dir or not Path(settings.photo_dir).is_dir():
        return
    db = SessionLocal()
    try:
        with lock:
            write_public(db, Path(settings.photo_dir))
    except Exception:  # never the caller's problem: the start-up, the daily job
        log.exception("Writing the list of shared photos failed.")
    finally:
        db.close()


def place_of(
    obs: Observation, home: Subscription | None
) -> tuple[float | None, float | None]:
    """Where the member stood: the report's own place, else the subscription's."""
    if obs.lat is not None:
        return obs.lat, obs.lon
    return (home.lat, home.lon) if home is not None else (None, None)


def share(db: Session, obs: Observation, folder: Path, public: bool) -> None:
    """
    Show *obs*'s photo to everyone, or stop.  Commits.

    The public routes go by the list, so a failure must leave the list on the
    private side of the row: the row first to show a photo, the list first to
    stop showing one.
    """
    obs.photo_public_at = utcnow() if public else None
    if public:
        db.commit()
        write_public(db, folder)
    else:
        unlist(db, folder)


def unlist(db: Session, folder: Path) -> None:
    """Write the list from rows that are changed but not committed, then commit them."""
    db.flush()
    write_public(db, folder)
    db.commit()


# ── The host's command line ───────────────────────────────────────────────────


def _close(db: Session, member: Recipient) -> None:
    """Close *member*'s account; the caller commits.  Nothing is deleted."""
    member.barred_at = utcnow()
    # No way back in: every browser is signed out here, a sign-in code and an
    # email change that were waiting go with it, and member.request_code
    # mails no new code.
    member.manage_token = new_token()
    end_sign_ins(db, member.id)
    member.signin_code = member.signin_expires_at = member.signin_tries = None
    member.pending_address = member.pending_token = member.pending_expires_at = None
    member.undo_address = member.undo_token = member.undo_expires_at = None
    db.query(Subscription).filter(Subscription.recipient_id == member.id).update(
        {Subscription.active: False}
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="opennight photos", description="Look after the public photos."
    )
    parser.add_argument("action", choices=("list", "remove", "bar", "allow"))
    parser.add_argument("what", nargs="?", help="a photo's name, or an address")
    args = parser.parse_args(argv)
    if not settings.photo_dir:
        parser.error("PHOTO_DIR is not set: this server keeps no photos.")
    if args.action != "list" and not args.what:
        parser.error(f"{args.action} needs a photo's name or an address.")
    folder = Path(settings.photo_dir)
    # A server that was updated and not yet started again has the old columns.
    init_db()
    # Loads its data now (seconds on a Pi), not in write_public with the database locked.
    site_timezone(0, 0)
    db = SessionLocal()
    try:
        shared = db.query(Observation).filter(Observation.photo_public_at.is_not(None))
        if args.action == "list":
            for obs in shared.order_by(Observation.observed_at.desc()):
                print(obs.photo, obs.observed_at.isoformat(), obs.recipient)
            for member in db.query(Recipient).filter(Recipient.barred_at.is_not(None)):
                print(
                    "barred:", member.address, f"{member.barred_at:%Y-%m-%dT%H:%M:%S}"
                )
            return
        if args.action == "remove":
            # As copied from the picture's address, with or without its ending.
            name = args.what.removesuffix(".jpg").removesuffix("_s")
            found = shared.filter(Observation.photo == name).all()
            if not found:
                parser.error(f"No public photo is named {name}.")
        else:
            who = db.query(Recipient).filter(Recipient.address == args.what).all()
            if not who:
                parser.error(f"No one gets alerts at {args.what}.")
            if args.action == "allow":
                if not any(member.barred_at for member in who):
                    parser.error(f"{args.what} is not barred.")
                for member in who:
                    member.barred_at = None
                db.commit()
                print(
                    f"allow: {args.what} can ask for a sign-in code again."
                    " Its alerts stay off until it turns them on."
                )
                return
            for member in who:
                _close(db, member)
            found = shared.filter(Observation.recipient == args.what).all()
        for obs in found:
            obs.photo_public_at = None
        unlist(db, folder)
        closed = "; its account is closed" if args.action == "bar" else ""
        print(
            f"{args.action}: {args.what}; {len(found)} photo(s) no longer public{closed}."
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
