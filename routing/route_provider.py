import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.core.cache import cache


PHOTON_URL = "https://photon.komoot.io/api/"
OSRM_URL = "https://router.project-osrm.org/route/v1/driving/"
OSRM_RATE_LIMIT_KEY = "routing:public-osrm-request"
METERS_PER_MILE = Decimal("1609.344")
ATTRIBUTION = "Routing by OSRM | Map data © OpenStreetMap contributors"


class ProviderError(Exception):
    """The provider was unreachable or returned an unexpected response."""


class InvalidLocation(ValueError):
    """The location could not be resolved to a point in the United States."""


class RouteUnavailable(ValueError):
    """The provider found no drivable route for the requested locations."""


class RouteRateLimited(ProviderError):
    """The public OSRM server allows one routing request per second."""


@dataclass(frozen=True)
class DrivingRoute:
    coordinates: list[tuple[float, float]]
    distance_miles: Decimal


def geocode_us_location(location: str) -> tuple[float, float]:
    query = urlencode({"q": location, "limit": 1})
    result = _request_json(f"{PHOTON_URL}?{query}")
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


def get_driving_route(start: tuple[float, float], finish: tuple[float, float]) -> DrivingRoute:
    path = ";".join(f"{longitude},{latitude}" for longitude, latitude in (start, finish))
    query = urlencode({"geometries": "geojson", "overview": "full", "generate_hints": "false"})
    if not cache.add(OSRM_RATE_LIMIT_KEY, True, timeout=1):
        raise RouteRateLimited("Try another route request in one second.")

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
    return DrivingRoute(coordinates, meters / METERS_PER_MILE)


def _request_json(url: str, *, check_route_error: bool = False) -> dict:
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
            # OSRM returns a 400 response for an unreachable route or unsnappable point.
            if check_route_error and error.code == 400:
                try:
                    result = json.load(error)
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


def _coordinates(point: list) -> tuple[float, float]:
    longitude, latitude = map(float, point)
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        raise ValueError("Coordinates are outside the latitude and longitude ranges.")
    return longitude, latitude
