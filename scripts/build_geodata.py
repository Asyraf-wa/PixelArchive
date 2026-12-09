"""Build src/pixelarchive/media/data/places.tsv.gz from GeoNames (CC BY 4.0).

    uv run python scripts/build_geodata.py               # downloads from download.geonames.org
    uv run python scripts/build_geodata.py --source DIR  # uses cities15000.zip etc. from DIR

Output columns: lat, lon, city, state, country, country code, population. Places with 15,000+
people (about 32,000) keep the file near 500 KB; media/geocode.py weighs distance by population.
"""

import argparse
import csv
import gzip
import io
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://download.geonames.org/export/dump/"
# Sections of a city (Paris 04, …) and places that no longer exist are not useful as "city".
SKIP_CODES = {"PPLX", "PPLH", "PPLQ", "PPLW"}
OUT = Path(__file__).resolve().parent.parent / "src/pixelarchive/media/data/places.tsv.gz"


def _read(source: Path | None, name: str) -> bytes:
    if source is not None:
        return (source / name).read_bytes()
    with urllib.request.urlopen(BASE + name, timeout=120) as r:  # noqa: S310  # fixed https URL
        return bytes(r.read())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=None)
    args = parser.parse_args()

    countries: dict[str, str] = {}
    for line in _read(args.source, "countryInfo.txt").decode().splitlines():
        if line and not line.startswith("#"):
            cols = line.split("\t")
            countries[cols[0]] = cols[4]
    admin1: dict[str, str] = {}
    for line in _read(args.source, "admin1CodesASCII.txt").decode().splitlines():
        code, name, *_ = line.split("\t")
        admin1[code] = name

    with zipfile.ZipFile(io.BytesIO(_read(args.source, "cities15000.zip"))) as z:
        text = z.read("cities15000.txt").decode()
    rows = []
    for line in text.splitlines():
        c = line.split("\t")
        if c[7] in SKIP_CODES:
            continue
        name, lat, lon, cc, a1, pop = c[1], float(c[4]), float(c[5]), c[8], c[10], c[14]
        rows.append(
            (
                f"{lat:.4f}",
                f"{lon:.4f}",
                name,
                admin1.get(f"{cc}.{a1}", ""),
                countries.get(cc, cc),
                cc,
                pop,
            )
        )
    rows.sort(key=lambda r: (r[5], r[2]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT, "wt", encoding="utf-8", compresslevel=9) as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerows(rows)
    print(f"{len(rows)} places → {OUT} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
