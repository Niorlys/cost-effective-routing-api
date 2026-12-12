import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPException
from math import ceil
from time import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.core.cache import cache, caches
from django.utils.http import parse_http_date_safe

from .geography import US_STATE_CODES


PHOTON_URL = "https://photon.komoot.io/api/"
OSRM_URL = "https://router.project-osrm.org/route/v1/driving/"
OSRM_RATE_LIMIT_KEY = "routing:public-osrm-request"
GEOCODE_CACHE_SECONDS = 24 * 60 * 60
ROUTE_CACHE_SECONDS = 60 * 60
METERS_PER_MILE = Decimal("1609.344")
ATTRIBUTION = "Routing by OSRM | Map data © OpenStreetMap contributors"


class ProviderError(Exception):
    """The provider was unreachable or returned an unexpected response."""


class InvalidLocation(ValueError):
    """The location could not be resolved to a point in the United States."""


class RouteUnavailable(ValueError):
    """The provider found no drivable route for the requested locations."""


class RouteRateLimited(ProviderError):
    """A public provider has reached its request limit."""

    def __init__(
        self, message: str = "Try another route request in one second.", retry_after: int = 1
    ):
        """Store the error message and the number of seconds to wait before retrying."""
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class DrivingRoute:
    coordinates: list[tuple[float, float]]
    distance_miles: Decimal


def geocode_cache_key(location: str) -> str:
    """Build a case-insensitive cache key for a whitespace-normalized location."""
    location_digest = sha256(location.casefold().encode()).hexdigest()
    return f"routing:geocode:{location_digest}"


def geocode_us_location(location: str) -> tuple[float, float]:
    """Resolve a location through Photon and return (longitude, latitude).

    Raise InvalidLocation if Photon finds no match or its top match is outside
    the United States.
    """
    parameters = {"q": location, "limit": 1}
    _, separator, region = location.rpartition(",")
    if separator and region.strip().upper() in US_STATE_CODES:
        parameters["countrycode"] = "US"
    result = _request_json(f"{PHOTON_URL}?{urlencode(parameters)}")
    try:
        match = result["features"][0]
        country = match["properties"].get("countrycode")
        coordinates = _coordinates(match["geometry"]["coordinates"])
    except IndexError as error:
        raise InvalidLocation("The location could not be found.") from error
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ProviderError("Unexpected geocoding response.") from error
    if country != "US":
        raise InvalidLocation("The location must be in the United States.")
    return coordinates


def check_routing_rate_limit() -> None:
    """Raise RouteRateLimited while the local OSRM request limit is active."""
    if cache.get(OSRM_RATE_LIMIT_KEY):
        raise RouteRateLimited()


def get_driving_route(start: tuple[float, float], finish: tuple[float, float]) -> DrivingRoute:
    """Return the driving route and distance in miles for two lon/lat pairs.

    Use the cached route when available. On a cache miss, enforce the local OSRM
    request limit and cache the validated route on success.
    """
    path = ";".join(f"{longitude},{latitude}" for longitude, latitude in (start, finish))
    route_digest = sha256(path.encode()).hexdigest()
    cache_key = f"routing:route:{route_digest}"
    route_cache = caches["routes"]
    cached_route = route_cache.get(cache_key)
    if cached_route is not None:
        return cached_route

    if not cache.add(OSRM_RATE_LIMIT_KEY, True, timeout=1):
        raise RouteRateLimited()

    query = urlencode({"geometries": "geojson", "overview": "full", "generate_hints": "false"})
    result = _request_json(f"{OSRM_URL}{path}?{query}", check_route_error=True)
    if result.get("code") in ("NoRoute", "NoSegment"):
        raise RouteUnavailable("No driving route connects the requested locations.")
    if result.get("code") != "Ok":
        raise ProviderError("OSRM did not return a successful response.")
    try:
        route = result["routes"][0]
        geometry = route["geometry"]
        coordinates = [_coordinates(point) for point in geometry["coordinates"]]
        meters = Decimal(str(route["distance"]))
        if (
            geometry["type"] != "LineString"
            or len(coordinates) < 2
            or not meters.is_finite()
            or meters < 0
            or (meters > 0 and all(point == coordinates[0] for point in coordinates))
        ):
            raise ValueError("Invalid distance or route geometry.")
    except (IndexError, InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise ProviderError("Unexpected directions response.") from error
    driving_route = DrivingRoute(coordinates, meters / METERS_PER_MILE)
    route_cache.set(cache_key, driving_route, timeout=ROUTE_CACHE_SECONDS)
    return driving_route


def _request_json(url: str, *, check_route_error: bool = False) -> dict:
    """Fetch a provider's JSON object and translate HTTP or decoding failures.

    When check_route_error is enabled, return OSRM's NoRoute and NoSegment
    payloads from HTTP 400 responses so the caller can handle them.
    """
    request = Request(
        url,
        headers={
            "Accept": "application/json, application/geo+json",
            "User-Agent": "CostEffectiveRoutingAssessment/1.0",
        },
    )
    try:
        with urlopen(request, timeout=5) as response:
            result = json.load(response, parse_float=Decimal)
    except HTTPError as error:
        with error:
            if error.code == 429:
                headers = error.headers or {}
                retry_after = _retry_after_seconds(headers.get("Retry-After", ""))
                raise RouteRateLimited("A route provider is rate-limited.", retry_after) from error
            # OSRM returns a 400 response for an unreachable route or unsnappable point.
            if check_route_error and error.code == 400:
                try:
                    result = json.load(error, parse_float=Decimal)
                except (HTTPException, OSError, ValueError):
                    pass
                else:
                    if isinstance(result, dict) and result.get("code") in ("NoRoute", "NoSegment"):
                        return result
        raise ProviderError("The routing provider returned an HTTP error.") from error
    except (HTTPException, OSError, ValueError) as error:
        raise ProviderError("The routing provider did not return valid JSON.") from error

    if not isinstance(result, dict):
        raise ProviderError("The routing provider did not return a JSON object.")
    return result


def _retry_after_seconds(value: str) -> int:
    """Parse Retry-After as seconds or an HTTP date, with a one-second minimum."""
    try:
        return max(1, int(value))
    except ValueError:
        retry_time = parse_http_date_safe(value)
        return max(1, ceil(retry_time - time())) if retry_time is not None else 1


def _coordinates(point: list) -> tuple[float, float]:
    """Convert a coordinate pair to floats and validate its longitude and latitude."""
    longitude, latitude = map(float, point)
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        raise ValueError("Coordinates are outside the latitude and longitude ranges.")
    return longitude, latitude
