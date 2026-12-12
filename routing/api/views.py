from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db import transaction
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from routing.fuel_optimizer import NoFeasibleFuelPlan
from routing.models import FuelStation
from routing.route_provider import (
    ATTRIBUTION,
    GEOCODE_CACHE_SECONDS,
    InvalidLocation,
    ProviderError,
    RouteRateLimited,
    RouteUnavailable,
    check_routing_rate_limit,
    geocode_cache_key,
    geocode_us_location,
    get_driving_route,
)
from routing.services import plan_fuel_stops

from .serializers import RouteRequestSerializer, RouteResponseSerializer


def _resolve_locations(start: str, finish: str) -> tuple[tuple[float, float], tuple[float, float]]:
    """Return the start and finish coordinates in (longitude, latitude) order.

    Reuse cached geocodes and look up distinct uncached locations concurrently
    after checking the OSRM rate limit. Raise a field-specific ValidationError
    if Photon cannot resolve a location in the United States.
    """
    locations = {"start": " ".join(start.split()), "finish": " ".join(finish.split())}
    keys = {field: geocode_cache_key(location) for field, location in locations.items()}
    coordinates = cache.get_many(keys.values())
    pending = {}
    for field, key in keys.items():
        if key not in coordinates:
            pending.setdefault(key, locations[field])

    if pending:
        check_routing_rate_limit()
        with ThreadPoolExecutor(max_workers=len(pending)) as executor:
            lookups = {
                key: executor.submit(geocode_us_location, location)
                for key, location in pending.items()
            }
            for field, key in keys.items():
                if key in coordinates:
                    continue
                try:
                    point = lookups[key].result()
                except InvalidLocation as error:
                    raise ValidationError({field: [str(error)]}) from error
                cache.set(key, point, timeout=GEOCODE_CACHE_SECONDS)
                coordinates[key] = point

    return coordinates[keys["start"]], coordinates[keys["finish"]]


@api_view(["POST"])
def calculate_route(request):
    serializer = RouteRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
        start, finish = _resolve_locations(
            serializer.validated_data["start"], serializer.validated_data["finish"]
        )
        route = get_driving_route(start, finish)
    except RouteUnavailable as error:
        return Response({"detail": str(error)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    except RouteRateLimited as error:
        return Response(
            {"detail": str(error)},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(error.retry_after)},
        )
    except ProviderError:
        return Response(
            {"detail": "The routing provider could not return a valid result."},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    route_map = {
        "type": "FeatureCollection",
        "attribution": ATTRIBUTION,
        "fix_map_url": "https://www.openstreetmap.org/fixthemap",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": route.coordinates},
                "properties": {"kind": "route"},
            }
        ],
    }
    try:
        with transaction.atomic():
            plan = plan_fuel_stops(route.coordinates, route.distance_miles)
            stations = FuelStation.objects.in_bulk(stop.station_id for stop in plan.fuel_stops)
    except NoFeasibleFuelPlan as error:
        return Response(
            {"detail": str(error), "map": route_map}, status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    fuel_stops = []
    for stop in plan.fuel_stops:
        station = stations[stop.station_id]
        fuel_stops.append(
            {
                "station_id": stop.station_id,
                "name": station.name,
                "mile": stop.mile,
                "price_per_gallon": stop.price_per_gallon,
                "gallons_purchased": stop.gallons_purchased,
            }
        )
        route_map["features"].append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [station.longitude, station.latitude]},
                "properties": {"kind": "fuel_stop", "station_id": stop.station_id, "name": station.name},
            }
        )

    return Response(
        RouteResponseSerializer(
            {
                "distance_miles": route.distance_miles,
                "fuel_consumed_gallons": plan.fuel_consumed_gallons,
                "fuel_purchase_cost_usd": plan.fuel_purchase_cost_usd,
                "fuel_stops": fuel_stops,
                "map": route_map,
            }
        ).data
    )
