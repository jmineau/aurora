"""
The ``opennight`` command.

    opennight serve       run the server
    opennight calibrate   fit the model to the logged observations
    opennight import      give past sightings and waiting reports their conditions
    opennight photos      list the public photos, or take one down

Each job has its own module and parser.  Only the one asked for is imported, so
``opennight --help`` is quick and the other commands never load the server.
"""

import argparse
import pkgutil
import sys

# Command -> (the function that runs it, called with the arguments after the
# command; its line in the help).
COMMANDS = {
    "serve": ("opennight.main:start", "run the server"),
    "calibrate": (
        "opennight.calibration.fit:main",
        "fit the model to the logged observations",
    ),
    "import": (
        "opennight.backfill:main",
        "import past sightings from a CSV, or give waiting reports their conditions",
    ),
    "photos": (
        "opennight.photos:main",
        "list the public photos, take one down, or bar or allow an address",
    ),
}


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="opennight",
        description="OpenNight, an aurora alert server.",
        epilog="`opennight COMMAND --help` shows the arguments of a command.",
    )
    commands = parser.add_subparsers(metavar="COMMAND", dest="command", required=True)
    for name, (_, summary) in COMMANDS.items():
        commands.add_parser(name, help=summary)
    # What follows the command is left to the command's own parser.
    target, _ = COMMANDS[parser.parse_args(argv[:1]).command]
    pkgutil.resolve_name(target)(argv[1:])
