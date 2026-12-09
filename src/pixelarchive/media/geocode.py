"""Offline reverse geocoding: GPS → city, state, country, from the bundled GeoNames table.

Nothing leaves the machine (AGENTS.md rule 8). The table lists places with 15,000+ people, so
the "city" is a nearby such place: good enough for browsing and filtering, not an address.
"""

import csv
import gzip
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np
import numpy.typing as npt

DATA = Path(__file__).parent / "data" / "places.tsv.gz"
EARTH_KM = 6371.0
MAX_KM = 150.0  # further than this from any listed place (open sea, poles): no answer


@dataclass(frozen=True)
class Place:
    city: str
    state: str | None
    country: str
    country_code: str
    distance_km: float


@dataclass
class _Table:
    lat: npt.NDArray[np.float64]  # radians
    lon: npt.NDArray[np.float64]
    weight: npt.NDArray[np.float64]  # log10(population): bigger places win close calls
    rows: list[tuple[str, str, str, str]]  # city, state, country, code


@cache
def _table(path: Path = DATA) -> _Table:
    lats: list[float] = []
    lons: list[float] = []
    pops: list[float] = []
    rows: list[tuple[str, str, str, str]] = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for lat, lon, city, state, country, code, pop in csv.reader(f, delimiter="\t"):
            lats.append(float(lat))
            lons.append(float(lon))
            pops.append(float(pop or 0))
            rows.append((city, state, country, code))
    weight = np.log10(np.maximum(np.array(pops), 1000.0))
    return _Table(np.radians(np.array(lats)), np.radians(np.array(lons)), weight, rows)


def reverse(lat: float, lon: float, *, path: Path = DATA) -> Place | None:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    t = _table(path)
    la, lo = np.radians(lat), np.radians(lon)
    # Haversine to every place: ~34k points, well under a millisecond with numpy.
    a = np.sin((t.lat - la) / 2) ** 2 + np.cos(la) * np.cos(t.lat) * np.sin((t.lon - lo) / 2) ** 2
    dist = 2 * EARTH_KM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
    if float(dist.min()) > MAX_KM:
        return None
    # Distance over log(population): in central Paris, "Paris" beats the district "Paris 04"
    # 100 m closer, while a town 1 km away still beats a big city 10 km away.
    score = np.where(dist <= MAX_KM, (dist + 0.5) / t.weight, np.inf)
    i = int(np.argmin(score))
    km = float(dist[i])
    city, state, country, code = t.rows[i]
    return Place(city, state or None, country, code, round(km, 1))
