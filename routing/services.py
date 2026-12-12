"""Find stations near a driving route and build a fuel plan."""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from decimal import Decimal
from itertools import groupby, pairwise
from math import cos, hypot, isfinite, radians
from statistics import median

from .fuel_optimizer import MAX_RANGE_MILES, FuelCandidate, FuelPlan, optimize_fuel_stops
from .geography import US_STATE_CODES
from .models import FuelPrice, FuelStation


MILES_PER_DEGREE = radians(1) * 3958.76


def plan_fuel_stops(
    coordinates: Sequence[tuple[float, float]],
    total_miles: Decimal,
    *,
    max_station_distance_miles: float = 2.0,
) -> FuelPlan:
    """Plan fuel purchases using GeoJSON points in (longitude, latitude) order.

    Only trips beyond the starting tank's range require a station search. Fuel
    consumption is based on the driving distance reported by the router.
    """
    if not total_miles.is_finite() or total_miles < 0:
        raise ValueError("The route distance must be finite and nonnegative.")
    if total_miles <= MAX_RANGE_MILES:
        return optimize_fuel_stops(total_miles, ())

    candidates = find_fuel_candidates(coordinates, total_miles, max_station_distance_miles)
    return optimize_fuel_stops(total_miles, candidates)


def find_fuel_candidates(
    coordinates: Sequence[tuple[float, float]],
    total_miles: Decimal,
    max_station_distance_miles: float,
) -> list[FuelCandidate]:
    """Find geocoded U.S. stations within the search radius of the route.

    Project each station onto its closest route segment and scale that position
    to the driving distance in miles. Use the median of each station's stored
    positive prices as its price per gallon.
    """
    if len(coordinates) < 2 or any(
        not (-180 <= longitude <= 180 and -90 <= latitude <= 90)
        for longitude, latitude in coordinates
    ):
        raise ValueError("The route must contain at least two valid coordinates.")
    if not isfinite(max_station_distance_miles) or max_station_distance_miles <= 0:
        raise ValueError("The station search distance must be finite and positive.")

    longitudes, latitudes = zip(*coordinates, strict=True)
    latitude_padding = max_station_distance_miles / MILES_PER_DEGREE
    south = min(latitudes) - latitude_padding
    north = max(latitudes) + latitude_padding
    highest_latitude = min(90, max(abs(south), abs(north)))
    longitude_padding = latitude_padding / cos(radians(highest_latitude))
    west = min(longitudes) - longitude_padding
    east = max(longitudes) + longitude_padding

    stations = FuelStation.objects.filter(
        state__in=US_STATE_CODES, latitude__range=(south, north)
    )
    # Keep a latitude-only bounding box when the corridor crosses the antimeridian.
    if -180 <= west <= east <= 180 and east - west < 180:
        stations = stations.filter(longitude__range=(west, east))

    station_points = list(
        stations.order_by("latitude").values_list("opis_id", "latitude", "longitude")
    )
    station_latitudes = [latitude for _, latitude, _ in station_points]
    nearby_stations = {}
    shape_miles = 0.0

    for (start_lon, start_lat), (end_lon, end_lat) in pairwise(coordinates):
        longitude_scale = MILES_PER_DEGREE * cos(radians((start_lat + end_lat) / 2))
        segment_x = _longitude_delta(start_lon, end_lon) * longitude_scale
        segment_y = (end_lat - start_lat) * MILES_PER_DEGREE
        segment_miles = hypot(segment_x, segment_y)
        if segment_miles == 0:
            continue

        first = bisect_left(station_latitudes, min(start_lat, end_lat) - latitude_padding)
        last = bisect_right(station_latitudes, max(start_lat, end_lat) + latitude_padding)
        for station_id, latitude, longitude in station_points[first:last]:
            offset_x = _longitude_delta(start_lon, longitude) * longitude_scale
            offset_y = (latitude - start_lat) * MILES_PER_DEGREE
            projection = (offset_x * segment_x + offset_y * segment_y) / segment_miles**2
            fraction = min(1.0, max(0.0, projection))
            distance = hypot(offset_x - fraction * segment_x, offset_y - fraction * segment_y)
            if distance <= max_station_distance_miles and (
                station_id not in nearby_stations or distance < nearby_stations[station_id][0]
            ):
                nearby_stations[station_id] = (distance, shape_miles + fraction * segment_miles)

        shape_miles += segment_miles

    if shape_miles == 0:
        raise ValueError("The route geometry must cover a positive distance.")

    prices = (
        FuelPrice.objects.filter(station_id__in=nearby_stations, retail_price__gt=0)
        .order_by("station_id")
        .values_list("station_id", "retail_price")
    )
    candidates = []
    for station_id, station_prices in groupby(prices, key=lambda row: row[0]):
        # Scale geometric progress to the driving distance reported by the router.
        route_fraction = nearby_stations[station_id][1] / shape_miles
        price = median(price for _, price in station_prices)
        candidates.append(
            FuelCandidate(station_id, total_miles * Decimal(str(route_fraction)), price)
        )
    return candidates


def _longitude_delta(start: float, end: float) -> float:
    """Return the signed shortest longitude difference in degrees."""
    return (end - start + 180) % 360 - 180
