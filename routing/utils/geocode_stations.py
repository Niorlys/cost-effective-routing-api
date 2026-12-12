"""Prepare the station coordinates CSV outside the request path."""

import argparse
import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from io import StringIO, TextIOWrapper
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import ZipFile

from ..geography import US_STATE_CODES
from .load_fuel_prices import DEFAULT_CSV_PATH
from .load_station_coordinates import COORDINATE_COLUMNS, DEFAULT_COORDINATE_PATH


CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
LOCALITY_RADIUS_MILES = 8
SAME_SITE_RADIUS_MILES = 0.1
STREET_NUMBER = re.compile(r"^\d+[A-Z]?\s+\S", re.I)
EXIT = re.compile(r"\bexit\b", re.I)
STORE_NUMBER = re.compile(r"#\s*(\d+)\b")
PLACE_SUFFIX = re.compile(r" (?:borough|cdp|city|municipality|town|village)$", re.I)
CHAIN_NAMES = {
    "7 eleven": ("7eleven", "7 eleven"),
    "allsups": ("allsups",),
    "caseys": ("caseys",),
    "circle k": ("circle k",),
    "flying j": ("flying j",),
    "kwik star": ("kwik star",),
    "kwik trip": ("kwik trip",),
    "loves": ("loves",),
    "maverik": ("maverik",),
    "petro": ("petro",),
    "pilot": ("pilot",),
    "quiktrip": ("quiktrip", "quik trip"),
    "racetrac": ("racetrac", "race trac"),
    "road ranger": ("road ranger",),
    "sapp bros": ("sapp bros", "sapp brothers"),
    "sheetz": ("sheetz",),
    "speedway": ("speedway",),
    "ta": ("ta", "travelcenters of america", "travel centers of america"),
    "wawa": ("wawa",),
}


@dataclass
class Station:
    address: str
    city: str
    state: str
    names: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Location:
    latitude: float
    longitude: float
    source: str
    source_id: str


@dataclass(frozen=True)
class FuelPoint:
    location: Location
    city: str
    state: str
    store_numbers: frozenset[str]


def read_stations(prices_path: Path) -> dict[int, Station]:
    stations = {}
    with prices_path.open(encoding="utf-8-sig", newline="") as csv_file:
        for row in csv.DictReader(csv_file):
            state = row["State"].strip()
            if state in US_STATE_CODES:
                station_id = int(row["OPIS Truckstop ID"])
                station = stations.setdefault(
                    station_id, Station(row["Address"].strip(), row["City"].strip(), state)
                )
                station.names.add(row["Truckstop Name"].strip())
    return stations


def census_locations(stations: dict[int, Station], results_path: Path) -> dict[int, Location]:
    addresses = {
        station_id: station for station_id, station in stations.items()
        if STREET_NUMBER.match(station.address) and not EXIT.search(station.address)
    }
    if not addresses:
        return {}

    if not results_path.exists():
        batch = StringIO(newline="")
        csv.writer(batch).writerows(
            (station_id, station.address, station.city, station.state, "")
            for station_id, station in sorted(addresses.items())
        )
        boundary = uuid4().hex
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="benchmark"\r\n\r\n'
            f'Public_AR_Current\r\n--{boundary}\r\n'
            'Content-Disposition: form-data; name="addressFile"; filename="stations.csv"\r\n'
            f"Content-Type: text/csv\r\n\r\n{batch.getvalue()}\r\n--{boundary}--\r\n"
        ).encode()
        request = Request(
            CENSUS_BATCH_URL,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "CostEffectiveRoutingAssessment/1.0",
            },
        )
        with urlopen(request, timeout=45) as response:
            results_path.write_bytes(response.read())

    locations = {}
    with results_path.open(encoding="utf-8-sig", newline="") as csv_file:
        for row in csv.reader(csv_file):
            station_id = int(row[0])
            if station_id in addresses and row[2:4] == ["Match", "Exact"]:
                longitude, latitude = map(float, row[5].split(","))
                if -90 <= latitude <= 90 and -180 <= longitude <= 180:
                    locations[station_id] = Location(latitude, longitude, "us_census", row[4])
    return locations


def read_places(places_path: Path) -> dict[tuple[str, str], list[tuple[float, float]]]:
    places = defaultdict(list)
    with ZipFile(places_path) as archive:
        with TextIOWrapper(archive.open(archive.namelist()[0]), encoding="utf-8-sig") as file:
            header = file.readline().strip()
            delimiter = "|" if "|" in header else "\t"
            reader = csv.DictReader(file, fieldnames=header.split(delimiter), delimiter=delimiter)
            for row in reader:
                name = _name_key(PLACE_SUFFIX.sub("", row["NAME"].strip()))
                places[row["USPS"], name].append((float(row["INTPTLAT"]), float(row["INTPTLONG"])))
    return places


def _name_key(name: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", name.lower().replace("'", "").replace("’", "")))


def _chain_key(name: str) -> str:
    for chain, aliases in CHAIN_NAMES.items():
        if any(name == alias or name.startswith(f"{alias} ") for alias in aliases):
            return chain
    return ""


def _miles(start: tuple[float, float], end: tuple[float, float]) -> float:
    start_lat, start_lon = map(radians, start)
    end_lat, end_lon = map(radians, end)
    a = (
        sin((end_lat - start_lat) / 2) ** 2
        + cos(start_lat) * cos(end_lat) * sin((end_lon - start_lon) / 2) ** 2
    )
    return 2 * 3958.76 * asin(sqrt(min(1, a)))


def read_osm_points(osm_path: Path) -> dict[tuple[str, str], list[FuelPoint]]:
    from pyarrow import parquet
    from shapely import from_wkb

    points = defaultdict(list)
    columns = parquet.ParquetFile(osm_path).schema_arrow.names
    fields = [
        name for name in (
            "osm_type", "osm_id", "name", "official_name", "short_name", "brand", "operator",
            "ref", "addr:city", "addr:state", "geometry",
        )
        if name in columns
    ]
    fuel = parquet.read_table(osm_path, columns=fields, filters=[("amenity", "=", "fuel")])
    for row in fuel.to_pylist():
        names = [row[field] for field in ("name", "official_name", "short_name") if row.get(field)]
        chains = {
            chain for label in (*names, row.get("brand") or "", row.get("operator") or "")
            if (chain := _chain_key(_name_key(label)))
        }
        if not row["geometry"] or not (names or chains):
            continue
        geometry = from_wkb(row["geometry"], on_invalid="ignore")
        if geometry is None or geometry.is_empty:
            continue
        position = geometry.representative_point()
        longitude, latitude = position.x, position.y
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            continue
        numbers = {number for name in names for number in STORE_NUMBER.findall(name)}
        ref = row.get("ref") or ""
        if ref.isdecimal():
            numbers.add(ref)
        state = (row.get("addr:state") or "").upper().strip().removeprefix("US-")
        point = FuelPoint(
            Location(latitude, longitude, "openstreetmap", f'{row["osm_type"]}/{row["osm_id"]}'),
            _name_key(row.get("addr:city") or ""),
            state if state in US_STATE_CODES else "",
            frozenset(number.lstrip("0") for number in numbers),
        )
        keys = {("name", _name_key(name)) for name in names}
        keys.update(("chain", chain) for chain in chains)
        for key in keys:
            points[key].append(point)
    return points


def match_osm_locations(
    stations: dict[int, Station],
    points: dict[tuple[str, str], list[FuelPoint]],
    places: dict[tuple[str, str], list[tuple[float, float]]],
) -> dict[int, Location]:
    chain_counts = Counter(
        (station.state, _name_key(station.city), chain)
        for station in stations.values()
        for chain in {_chain_key(_name_key(name)) for name in station.names} - {""}
    )
    matches = {}
    for station_id, station in stations.items():
        city = _name_key(station.city)
        locality = (station.state, city)
        nearby_places = places.get(locality, ())
        candidates = defaultdict(set)
        for name in station.names:
            key = _name_key(name)
            numbers = {number.lstrip("0") for number in STORE_NUMBER.findall(name)}
            for point in points.get(("name", key), ()):
                candidates[3].add(point)
            if chain := _chain_key(key):
                for point in points.get(("chain", chain), ()):
                    if numbers & point.store_numbers:
                        candidates[4].add(point)
                    elif (
                        (not numbers or not point.store_numbers)
                        and chain_counts[(*locality, chain)] == 1
                    ):
                        candidates[2].add(point)

        # A branch number is stronger evidence than an exact name or a chain name alone.
        for strength in (4, 3, 2):
            nearby = []
            for point in candidates[strength]:
                if point.state and point.state != station.state:
                    continue
                location = point.location
                distance = min(
                    (
                        _miles(place, (location.latitude, location.longitude))
                        for place in nearby_places if abs(place[0] - location.latitude) <= 0.12
                    ),
                    default=float("inf"),
                )
                if distance <= LOCALITY_RADIUS_MILES or (point.city == city and point.state == station.state):
                    nearby.append((distance, location))
            if nearby:
                nearby.sort(key=lambda candidate: (candidate[0], candidate[1].source_id))
                best = nearby[0][1]
                if all(
                    _miles((best.latitude, best.longitude), (other.latitude, other.longitude))
                    <= SAME_SITE_RADIUS_MILES
                    for _, other in nearby[1:]
                ):
                    matches[station_id] = best
                break

    assigned = Counter(location.source_id for location in matches.values())
    return {
        station_id: location for station_id, location in matches.items()
        if assigned[location.source_id] == 1
    }


def write_coordinates(path: Path, matches: dict[int, Location]) -> None:
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", newline="", delete=False) as file:
        temp_path = Path(file.name)
        try:
            writer = csv.writer(file, lineterminator="\n")
            writer.writerow(COORDINATE_COLUMNS)
            for station_id, point in sorted(matches.items()):
                writer.writerow(
                    (station_id, f"{point.latitude:.7f}", f"{point.longitude:.7f}", point.source, point.source_id)
                )
            file.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--osm-parquet", type=Path, required=True)
    parser.add_argument("--places-zip", type=Path, required=True)
    parser.add_argument("--census-results", type=Path, required=True)
    parser.add_argument("--prices", type=Path, default=DEFAULT_CSV_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_COORDINATE_PATH)
    args = parser.parse_args()

    stations = read_stations(args.prices)
    census = census_locations(stations, args.census_results)
    osm = match_osm_locations(stations, read_osm_points(args.osm_parquet), read_places(args.places_zip))
    matches = {**osm, **census}
    if not matches:
        parser.error("No stations could be matched to coordinates.")
    write_coordinates(args.output, matches)
    print(f"Wrote {len(matches):,} of {len(stations):,} U.S. station coordinates to {args.output}.")
    print(f"Sources: {dict(Counter(location.source for location in matches.values()))}")


if __name__ == "__main__":
    main()
