import argparse
import csv
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

import django
from django.core.exceptions import ValidationError
from django.db import transaction


DEFAULT_CSV_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "fuel-prices-for-be-assessment.csv"
)
CSV_COLUMNS = (
    "OPIS Truckstop ID",
    "Truckstop Name",
    "Address",
    "City",
    "State",
    "Rack ID",
    "Retail Price",
)


def load_fuel_prices(csv_path: Path) -> tuple[int, int]:
    from routing.models import FuelPrice, FuelStation

    stations = {}
    prices = set()
    price_field = FuelPrice._meta.get_field("retail_price")

    with csv_path.open(encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file, strict=True)
        missing_columns = set(CSV_COLUMNS).difference(reader.fieldnames or ())
        if missing_columns:
            raise ValueError(f"Missing CSV columns: {', '.join(sorted(missing_columns))}")

        for row in reader:
            values = [(row[column] or "").strip() for column in CSV_COLUMNS]
            if None in row or not all(values):
                raise ValueError(
                    f"CSV line {reader.line_num}: expected all required fields to be populated."
                )

            opis_id, name, address, city, state, rack_id, retail_price = values
            try:
                station_id = int(opis_id)
                rack_number = int(rack_id)
                price = Decimal(retail_price)
                price_field.run_validators(price)
                if station_id <= 0 or rack_number < 0 or price <= 0:
                    raise ValueError(
                        "Station ID and price must be positive, and rack ID cannot be negative."
                    )
            except (InvalidOperation, ValidationError, ValueError) as error:
                raise ValueError(f"CSV line {reader.line_num}: {error}") from error

            # The first row provides the display name when the CSV lists station aliases.
            if station_id not in stations:
                stations[station_id] = FuelStation(
                    opis_id=station_id,
                    name=name,
                    address=address,
                    city=city,
                    state=state,
                    rack_id=rack_number,
                )
            prices.add((station_id, price))

    with transaction.atomic():
        FuelStation.objects.bulk_create(
            stations.values(),
            update_conflicts=True,
            unique_fields=["opis_id"],
            update_fields=["name", "address", "city", "state", "rack_id"],
        )
        FuelPrice.objects.bulk_create(
            [
                FuelPrice(station_id=station_id, retail_price=price)
                for station_id, price in prices
            ],
            ignore_conflicts=True,
        )

    return len(stations), len(prices)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Load fuel stations and retail prices from a CSV file."
    )
    parser.add_argument("csv_path", type=Path, nargs="?", default=DEFAULT_CSV_PATH)
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()

    try:
        station_count, price_count = load_fuel_prices(args.csv_path)
    except (OSError, UnicodeError, csv.Error, ValueError) as error:
        parser.exit(1, f"Could not load fuel prices: {error}\n")

    print(
        f"Processed {station_count:,} fuel stations and {price_count:,} distinct fuel prices."
    )


if __name__ == "__main__":
    main()
