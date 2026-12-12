import argparse
import csv
import os
from pathlib import Path

import django
from django.db import transaction

from .geography import US_STATE_CODES


DEFAULT_COORDINATE_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "fuel-station-coordinates.csv"
)
COORDINATE_COLUMNS = ("opis_id", "latitude", "longitude", "source", "source_id")


def load_station_coordinates(csv_path: Path) -> int:
    from .models import FuelStation

    coordinates = {}
    with csv_path.open(encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file, strict=True)
        missing = set(COORDINATE_COLUMNS[:4]).difference(reader.fieldnames or ())
        if missing:
            raise ValueError(f"Missing CSV columns: {', '.join(sorted(missing))}")

        for row in reader:
            try:
                station_id = int(row["opis_id"])
                latitude = float(row["latitude"])
                longitude = float(row["longitude"])
            except (TypeError, ValueError) as error:
                raise ValueError(f"CSV line {reader.line_num}: invalid station ID or coordinates.") from error
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError(f"CSV line {reader.line_num}: coordinates are out of range.")
            if not (row["source"] or "").strip():
                raise ValueError(f"CSV line {reader.line_num}: a coordinate source is required.")
            if station_id in coordinates:
                raise ValueError(f"CSV line {reader.line_num}: repeated station ID {station_id}.")
            coordinates[station_id] = (latitude, longitude)

    if not coordinates:
        raise ValueError("The coordinates CSV contains no stations.")

    with transaction.atomic():
        stations = FuelStation.objects.filter(state__in=US_STATE_CODES).in_bulk(coordinates)
        missing_stations = coordinates.keys() - stations.keys()
        if missing_stations:
            first_ids = ", ".join(map(str, sorted(missing_stations)[:5]))
            raise ValueError(f"Unknown U.S. station IDs: {first_ids}. Load the fuel price CSV first.")

        for station_id, (latitude, longitude) in coordinates.items():
            stations[station_id].latitude = latitude
            stations[station_id].longitude = longitude
        return FuelStation.objects.bulk_update(stations.values(), ["latitude", "longitude"])


def main() -> None:
    parser = argparse.ArgumentParser(description="Load geocoded fuel station coordinates into SQLite.")
    parser.add_argument("csv_path", type=Path, nargs="?", default=DEFAULT_COORDINATE_PATH)
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()

    try:
        station_count = load_station_coordinates(args.csv_path)
    except (OSError, csv.Error, ValueError) as error:
        parser.exit(1, f"Could not load station coordinates: {error}\n")
    print(f"Updated coordinates for {station_count:,} U.S. fuel stations.")


if __name__ == "__main__":
    main()
