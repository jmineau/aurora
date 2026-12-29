"""
One-time script that wrote the sky chart's star table (sky_stars.json).

It downloads nothing.  Save these two pages and pass their paths:

1. Bright Star Catalogue, 5th revised edition (Hoffleit & Warren 1991), VizieR
   V/50, every star of V < 6.55 as tab-separated text:
   https://vizier.cds.unistra.fr/viz-bin/asu-tsv?-source=V/50/catalog&Vmag=%3C6.55&-out=HR,Name,HD,RAJ2000,DEJ2000,Vmag&-out.max=10000&-oc.form=dec
2. IAU Catalog of Star Names (IAU WGSN, CC BY):
   https://www.pas.rochester.edu/~emamajek/WGSN/IAU-CSN.txt

The table keeps the stars of V <= 3.05 and those a figure below joins, with
their names, and the rest as bare numbers ("faint").  The
figures are this project's own simple ones, written as chains of Bayer letters:
no catalogue of constellation lines was copied.  The script also compares each
named star with the position and magnitude the IAU list gives, as a check on
the reading of the first page.

Usage:
    python data/build_sky_stars.py bsc.tsv IAU-CSN.txt
"""

import json
import math
import re
import sys
from pathlib import Path

_OUTPUT = Path(__file__).parent.parent / "src/opennight/public/static/sky_stars.json"
_MAG_LIMIT = 3.05

# Name, the constellation's abbreviation, and chains of stars to join.  A star
# is its Bayer letter as the catalogue writes it ("alp", "pi3"), a Flamsteed
# number ("f41"), or one of another constellation ("And.alp").
FIGURES = (
    ("Ursa Major", "UMa", "eta zet eps del alp bet gam del"),
    ("Ursa Minor", "UMi", "alp del eps zet bet gam"),
    ("Cassiopeia", "Cas", "eps del gam alp bet"),
    ("Cepheus", "Cep", "alp bet gam iot zet alp, bet iot"),
    ("Draco", "Dra", "lam kap alp iot the eta zet chi eps del xi gam bet xi"),
    ("Cygnus", "Cyg", "alp gam eta bet1, zet eps gam del"),
    ("Lyra", "Lyr", "alp zet1 bet gam del2 zet1"),
    ("Aquila", "Aql", "gam alp bet, alp del lam, zet del the"),
    ("Hercules", "Her", "eps zet eta pi eps, zet bet gam, eps del"),
    ("Boötes", "Boo", "alp eps del bet gam rho alp eta"),
    ("Corona Borealis", "CrB", "the bet alp gam eps"),
    ("Leo", "Leo", "eps mu zet gam1 eta alp the bet del gam1, del the"),
    ("Virgo", "Vir", "bet eta gam del eps, gam the alp, del zet"),
    ("Libra", "Lib", "sig alp2 bet gam"),
    (
        "Scorpius",
        "Sco",
        "bet1 del pi, del sig alp tau eps mu1 zet2 eta the iot1 kap lam ups",
    ),
    (
        "Sagittarius",
        "Sgr",
        "gam2 del eps gam2, del lam phi zet eps, del phi sig tau zet",
    ),
    ("Capricornus", "Cap", "alp2 bet psi ome zet del gam iot the alp2"),
    ("Aquarius", "Aqr", "eps bet alp gam zet2 eta, alp the lam del"),
    ("Pisces", "Psc", "tau eta omi alp nu eps del ome iot the gam"),
    ("Aries", "Ari", "f41 alp bet"),
    ("Taurus", "Tau", "zet alp the2 gam del1 eps bet, gam lam xi omi"),
    ("Gemini", "Gem", "alp tau eps mu eta, bet ups del zet gam, alp bet, del lam xi"),
    ("Cancer", "Cnc", "iot del bet, del alp"),
    (
        "Orion",
        "Ori",
        "alp lam gam del eps zet alp, zet kap bet del, pi2 pi3 pi4 pi5 pi6",
    ),
    ("Canis Major", "CMa", "bet alp omi2 del eta, del eps zet"),
    ("Canis Minor", "CMi", "alp bet"),
    ("Auriga", "Aur", "alp bet the iot eps alp"),
    ("Perseus", "Per", "eta gam alp del eps xi zet, alp kap bet rho"),
    ("Andromeda", "And", "alp del bet gam1, bet mu nu"),
    (
        "Pegasus",
        "Peg",
        "alp bet And.alp gam alp xi zet the eps, bet mu lam iot kap, bet eta pi2",
    ),
    ("Triangulum", "Tri", "alp bet gam alp"),
    (
        "Cetus",
        "Cet",
        "alp mu xi2 gam alp, gam del omi zet the eta iot bet tau zet",
    ),
    (
        "Eridanus",
        "Eri",
        "bet ome mu nu omi1 gam pi del eps eta tau1 tau3 tau4 tau5 tau6 ups1 "
        "ups2 f43 ups4 the1 iot kap phi chi alp",
    ),
    ("Lepus", "Lep", "mu alp bet eps mu, alp zet eta, bet gam del"),
    ("Columba", "Col", "eps alp bet gam del"),
    (
        "Hydra",
        "Hya",
        "del sig eta zet eps del, zet the iot alp ups1 lam mu nu xi bet gam pi",
    ),
    ("Corvus", "Crv", "alp eps gam del bet eps"),
    ("Crater", "Crt", "alp bet gam del alp"),
    ("Canes Venatici", "CVn", "alp2 bet"),
    ("Ophiuchus", "Oph", "alp bet eta zet eps del lam kap alp, eta the"),
    ("Serpens", "Ser", "bet gam kap bet del alp eps mu"),
    ("Sagitta", "Sge", "gam del alp, del bet"),
    ("Delphinus", "Del", "alp bet del gam2 alp, bet eps"),
    ("Piscis Austrinus", "PsA", "alp eps mu bet gam del alp, mu iot"),
    ("Grus", "Gru", "gam lam del1 bet eps zet, alp bet iot the"),
    ("Phoenix", "Phe", "alp bet gam del zet bet"),
    ("Centaurus", "Cen", "alp1 bet eps zet mu nu the, nu iot, eps gam del, zet eta"),
    ("Crux", "Cru", "alp1 gam, bet del"),
    ("Carina", "Car", "alp chi eps iot the ome bet"),
    ("Vela", "Vel", "gam2 lam psi mu phi kap del gam2"),
    ("Puppis", "Pup", "rho xi pi nu tau sig zet rho"),
    ("Lupus", "Lup", "alp bet del gam eps zet alp"),
    ("Ara", "Ara", "alp bet gam del eta zet eps1 alp"),
    ("Triangulum Australe", "TrA", "alp bet gam alp"),
    ("Pavo", "Pav", "alp bet del eps zet eta pi xi lam del"),
    ("Hydrus", "Hyi", "alp bet gam alp"),
)


def _degrees(text: str, hours: bool) -> float:
    sign = -1.0 if text.strip().startswith("-") else 1.0
    a, b, c = (abs(float(part)) for part in text.split())
    return sign * (a + b / 60 + c / 3600) * (15.0 if hours else 1.0)


def read_bsc(path: str) -> list[dict]:
    stars = []
    for line in Path(path).read_text().splitlines():
        cells = line.split("\t")
        if len(cells) != 6 or not cells[0].strip().isdigit():
            continue
        name = cells[1].ljust(10)
        letter = (name[3:6].strip() + name[6].strip()).lower()
        stars.append(
            {
                "key": f"{name[7:10]}.{letter or 'f' + name[:3].strip()}",
                "hd": cells[2].strip(),
                "ra": _degrees(cells[3], hours=True),
                "dec": _degrees(cells[4], hours=False),
                "mag": float(cells[5]),
            }
        )
    return stars


def read_names(path: str) -> dict[str, tuple[str, float, float, float]]:
    """HD number -> (name, magnitude, RA, Dec) from the IAU list."""
    names = {}
    for line in Path(path).read_text().splitlines():
        cells = line.split()
        dated = [i for i, c in enumerate(cells) if re.fullmatch(r"\d{4}-\d\d-\d\d", c)]
        if line.startswith(("#", "$")) or not dated or cells[dated[0] - 3] == "_":
            continue
        d = dated[0]
        try:
            mag = float(cells[d - 6])
        except ValueError:
            continue
        names[cells[d - 3]] = (
            line[:18].strip(),
            mag,
            float(cells[d - 2]),
            float(cells[d - 1]),
        )
    return names


def main(bsc_path: str, names_path: str) -> None:
    stars = sorted(read_bsc(bsc_path), key=lambda s: s["mag"])
    names = read_names(names_path)
    by_key: dict[str, dict] = {}
    single: list[dict] = []
    for s in stars:  # brightest first
        # A pair closer than 0.05 degrees is one star to the eye: the brighter stands for both.
        twin = next(
            (
                t
                for t in single
                if abs(t["dec"] - s["dec"]) < 0.05
                and abs(t["ra"] - s["ra"]) * math.cos(math.radians(s["dec"])) < 0.05
            ),
            None,
        )
        if twin is None:
            single.append(s)
        by_key.setdefault(s["key"], twin or s)
    stars = single

    figures = []
    for name, abbr, chains in FIGURES:
        lines = []
        for chain in chains.split(","):
            ends = [
                by_key[key if "." in key else f"{abbr}.{key}"] for key in chain.split()
            ]
            lines += list(zip(ends, ends[1:], strict=False))
        figures.append((name, lines))

    joined = {id(s) for _, lines in figures for pair in lines for s in pair}
    kept = [s for s in stars if s["mag"] <= _MAG_LIMIT or id(s) in joined]
    index = {id(s): i for i, s in enumerate(kept)}
    faint = [s for s in stars if id(s) not in index]

    worst = 0.0
    for s in kept:
        s["name"] = ""
        if s["hd"] in names:
            s["name"], mag, ra, dec = names[s["hd"]]
            apart = math.hypot(
                (ra - s["ra"]) * math.cos(math.radians(dec)), dec - s["dec"]
            )
            worst = max(worst, apart)
            if apart > 0.02 or abs(mag - s["mag"]) > 0.35:
                print(
                    f"differs from the IAU list: {s['name']} {apart:.3f} deg, {mag} / {s['mag']}"
                )
    named = sum(bool(s["name"]) for s in kept)
    print(
        f"{len(kept)} stars and {len(faint)} faint ones, {named} named and checked, largest difference {worst:.4f} deg"
    )

    _OUTPUT.write_text(
        json.dumps(
            {
                "source": "Positions (J2000) and V magnitudes: Bright Star Catalogue, "
                "5th revised edition (Hoffleit & Warren 1991), from VizieR V/50. "
                "Names: IAU Catalog of Star Names (IAU WGSN, CC BY). "
                "Constellation figures: OpenNight's own.",
                "stars": [
                    [round(s["ra"], 2), round(s["dec"], 2), s["mag"], s["name"]]
                    for s in kept
                ],
                # RA, Dec and magnitude of one star after another, in tenths: brightest first.
                "faint": [
                    round(10 * s[key]) for s in faint for key in ("ra", "dec", "mag")
                ],
                "figures": [
                    [name, [[index[id(a)], index[id(b)]] for a, b in lines]]
                    for name, lines in figures
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
