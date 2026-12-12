"""Optimize fuel purchases along a fixed driving route."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP


MILES_PER_GALLON = Decimal("10")
MAX_RANGE_MILES = Decimal("500")


class NoFeasibleFuelPlan(ValueError):
    """The route cannot be covered with the available fuel stations."""


@dataclass(frozen=True)
class FuelCandidate:
    """A station's mile marker and price per gallon along the route."""

    station_id: int
    mile: Decimal
    price_per_gallon: Decimal


@dataclass(frozen=True)
class FuelStop:
    """A planned purchase at a station, measured in gallons."""

    station_id: int
    mile: Decimal
    price_per_gallon: Decimal
    gallons_purchased: Decimal


@dataclass(frozen=True)
class FuelPlan:
    """Ordered stops, total fuel consumption, and purchase cost in USD."""

    fuel_stops: tuple[FuelStop, ...]
    fuel_consumed_gallons: Decimal
    fuel_purchase_cost_usd: Decimal


def optimize_fuel_stops(
    total_miles: Decimal, candidates: Sequence[FuelCandidate]
) -> FuelPlan:
    """Minimize fuel spending from a full 50-gallon tank at 10 miles per gallon.

    Buy enough to reach the next cheaper station within range. When none is
    reachable, buy up to the tank capacity or the fuel needed to finish the trip,
    whichever is less. Raise NoFeasibleFuelPlan if the available stations cannot
    cover the route.
    """
    if not total_miles.is_finite() or total_miles < 0:
        raise ValueError("The route distance must be finite and nonnegative.")

    for candidate in candidates:
        if not candidate.mile.is_finite() or not 0 <= candidate.mile <= total_miles:
            raise ValueError("Fuel station positions must be within the route.")
        if not candidate.price_per_gallon.is_finite() or candidate.price_per_gallon <= 0:
            raise ValueError("Fuel prices must be finite and positive.")

    stations = sorted(
        (candidate for candidate in candidates if 0 < candidate.mile < total_miles),
        key=lambda candidate: (candidate.mile, candidate.price_per_gallon, candidate.station_id),
    )

    # Use the destination as a zero-price sentinel so purchases stop at arrival.
    cheaper_stations = [(total_miles, Decimal("0"))]
    target_ranges = []
    for station in reversed(stations):
        while cheaper_stations[-1][1] >= station.price_per_gallon:
            cheaper_stations.pop()
        target_ranges.append(min(MAX_RANGE_MILES, cheaper_stations[-1][0] - station.mile))
        cheaper_stations.append((station.mile, station.price_per_gallon))

    miles_remaining = MAX_RANGE_MILES
    previous_mile = Decimal("0")
    purchase_cost = Decimal("0")
    stops = []
    for station, target_range in zip(stations, reversed(target_ranges), strict=True):
        miles_remaining -= station.mile - previous_mile
        if miles_remaining < 0:
            raise NoFeasibleFuelPlan(
                "A gap between fuel stations exceeds the 500-mile range."
            )

        if target_range > miles_remaining:
            gallons = (target_range - miles_remaining) / MILES_PER_GALLON
            stops.append(
                FuelStop(station.station_id, station.mile, station.price_per_gallon, gallons)
            )
            purchase_cost += gallons * station.price_per_gallon
            miles_remaining = target_range
        previous_mile = station.mile

    if miles_remaining < total_miles - previous_mile:
        raise NoFeasibleFuelPlan("The destination cannot be reached with the available fuel stations.")

    return FuelPlan(
        fuel_stops=tuple(stops),
        fuel_consumed_gallons=total_miles / MILES_PER_GALLON,
        fuel_purchase_cost_usd=purchase_cost.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ),
    )
