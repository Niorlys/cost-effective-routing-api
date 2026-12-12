import json
from decimal import Decimal
from email.utils import formatdate
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from routing.models import FuelPrice, FuelStation
from routing.route_provider import OSRM_RATE_LIMIT_KEY


def upstream_json(payload):
    return BytesIO(json.dumps(payload).encode())


def geocoded(point, country="US"):
    return upstream_json(
        {"features": [{"geometry": {"coordinates": point}, "properties": {"countrycode": country}}]}
    )


def driving_route(distance=965606.4):
    return upstream_json(
        {
            "code": "Ok",
            "routes": [
                {
                    "distance": distance,
                    "geometry": {"type": "LineString", "coordinates": [[-100, 39], [-90, 39]]},
                }
            ],
        }
    )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "routing-api-tests",
        }
    }
)
class RouteApiTests(APITestCase):
    locations = {"start": "Goodland, KS", "finish": "St. Louis, MO"}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @patch("routing.route_provider.urlopen")
    def test_returns_geojson_and_fuel_plan_with_one_routing_request(self, http):
        station = FuelStation.objects.create(
            opis_id=42, name="Truck Stop", address="Highway Exit", city="Test City",
            state="MO", rack_id=1, latitude=39, longitude=-94,
        )
        FuelPrice.objects.create(station=station, retail_price=Decimal("3.40"))
        http.side_effect = [geocoded([-100, 39]), geocoded([-90, 39]), driving_route()]

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 200)
        requests = [call.args[0] for call in http.call_args_list]
        self.assertEqual(len(requests), 3)
        self.assertEqual(
            [urlsplit(request.full_url).hostname for request in requests],
            ["photon.komoot.io", "photon.komoot.io", "router.project-osrm.org"],
        )
        self.assertEqual(parse_qs(urlsplit(requests[0].full_url).query)["q"], ["Goodland, KS"])
        self.assertEqual(parse_qs(urlsplit(requests[1].full_url).query)["q"], ["St. Louis, MO"])
        for geocode_request in requests[:2]:
            query = parse_qs(urlsplit(geocode_request.full_url).query)
            self.assertEqual(query["countrycode"], ["US"])
        self.assertEqual(urlsplit(requests[2].full_url).path, "/route/v1/driving/-100.0,39.0;-90.0,39.0")
        self.assertNotIn("Authorization", requests[2].headers)

        payload = response.json()
        self.assertEqual(payload["distance_miles"], "600.00")
        self.assertEqual(payload["fuel_consumed_gallons"], "60.000")
        self.assertEqual(payload["fuel_purchase_cost_usd"], "34.00")
        self.assertEqual(payload["fuel_stops"][0]["gallons_purchased"], "10.000")
        self.assertEqual(payload["fuel_stops"][0]["station_id"], station.pk)
        self.assertEqual(payload["map"]["type"], "FeatureCollection")
        line, marker = payload["map"]["features"]
        self.assertEqual(line["geometry"]["type"], "LineString")
        self.assertEqual(marker["geometry"], {"type": "Point", "coordinates": [-94, 39]})

    @patch("routing.route_provider.urlopen")
    def test_rejects_locations_outside_the_us_before_routing(self, http):
        for field, results in (
            ("start", [geocoded([-79, 43], country="CA")]),
            ("finish", [geocoded([-100, 39]), geocoded([-79, 43], country="CA")]),
        ):
            with self.subTest(field=field):
                http.reset_mock()
                http.side_effect = results
                response = self.client.post(
                    reverse("route"), {**self.locations, field: "Toronto, Canada"}, format="json"
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
                self.assertEqual(http.call_count, len(results))
                foreign_query = parse_qs(urlsplit(http.call_args.args[0].full_url).query)
                self.assertNotIn("countrycode", foreign_query)

    @patch("routing.route_provider.urlopen")
    def test_reuses_geocodes_for_equivalent_location_text(self, http):
        http.side_effect = [
            geocoded([-100, 39]), geocoded([-90, 39]), driving_route(80467.2), driving_route(80467.2)
        ]
        first_response = self.client.post(reverse("route"), self.locations, format="json")
        cache.delete(OSRM_RATE_LIMIT_KEY)

        second_response = self.client.post(
            reverse("route"), {"start": "  GOODLAND,  ks ", "finish": "st. louis, mo"}, format="json"
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(http.call_count, 4)
        self.assertEqual(urlsplit(http.call_args.args[0].full_url).hostname, "router.project-osrm.org")

    @patch("routing.route_provider.urlopen")
    def test_rejects_a_missing_location_without_calling_providers(self, http):
        response = self.client.post(reverse("route"), {"start": "Goodland, KS"}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertIn("finish", response.json())
        http.assert_not_called()

    @patch("routing.route_provider.urlopen")
    def test_returns_the_route_when_no_fuel_plan_is_possible(self, http):
        http.side_effect = [geocoded([-100, 39]), geocoded([-90, 39]), driving_route()]

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["map"]["features"][0]["geometry"]["type"], "LineString")

    @patch("routing.route_provider.urlopen")
    def test_handles_an_osrm_no_route_response(self, http):
        no_route = HTTPError(
            "https://router.project-osrm.org", 400, "Bad request", {},
            upstream_json({"code": "NoRoute"}),
        )
        http.side_effect = [geocoded([-100, 39]), geocoded([-90, 39]), no_route]

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 422)
        self.assertIn("No driving route", response.json()["detail"])

    @patch("routing.route_provider.urlopen")
    def test_respects_the_public_osrm_request_limit(self, http):
        cache.set(OSRM_RATE_LIMIT_KEY, True, timeout=60)

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "1")
        http.assert_not_called()

    @patch("routing.route_provider.urlopen")
    def test_returns_retry_delay_when_photon_is_rate_limited(self, http):
        for headers, retry_after in (({"Retry-After": "20"}, "20"), (None, "1")):
            with self.subTest(headers=headers):
                http.reset_mock()
                http.side_effect = HTTPError(
                    "https://photon.komoot.io", 429, "Too many requests", headers, BytesIO()
                )

                response = self.client.post(reverse("route"), self.locations, format="json")

                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers["Retry-After"], retry_after)
                http.assert_called_once()

    @patch("routing.route_provider.time", return_value=1735689600)
    @patch("routing.route_provider.urlopen")
    def test_converts_osrm_retry_date_to_seconds(self, http, clock):
        rate_limit = HTTPError(
            "https://router.project-osrm.org", 429, "Too many requests",
            {"Retry-After": formatdate(clock.return_value + 30, usegmt=True)}, BytesIO(),
        )
        http.side_effect = [geocoded([-100, 39]), geocoded([-90, 39]), rate_limit]

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "30")

    @patch("routing.route_provider.urlopen", side_effect=TimeoutError)
    def test_handles_provider_failure(self, http):
        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 502)
        http.assert_called_once()
