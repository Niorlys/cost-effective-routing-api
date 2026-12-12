import json
from decimal import Decimal
from email.utils import formatdate
from io import BytesIO
from threading import Barrier
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from django.core.cache import cache, caches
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


def geocode_test_location(location):
    if location == "Toronto, Canada":
        return geocoded([-79, 43], country="CA")
    return geocoded({"Goodland, KS": [-100, 39], "St. Louis, MO": [-90, 39]}[location])


def mock_providers(http, *, geocode=geocode_test_location, route=driving_route):
    def respond(request, *, timeout):
        url = urlsplit(request.full_url)
        if url.hostname == "photon.komoot.io":
            return geocode(parse_qs(url.query)["q"][0])
        if url.hostname == "router.project-osrm.org":
            return route()
        raise AssertionError(f"Unexpected provider: {url.hostname}")

    http.side_effect = respond


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "routing-api-tests",
        },
        "routes": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "routing-route-tests",
        },
    }
)
class RouteApiTests(APITestCase):
    locations = {"start": "Goodland, KS", "finish": "St. Louis, MO"}

    def setUp(self):
        for backend in (cache, caches["routes"]):
            backend.clear()
            self.addCleanup(backend.clear)

    @patch("routing.route_provider.urlopen")
    def test_returns_geojson_and_fuel_plan_with_one_routing_request(self, http):
        station = FuelStation.objects.create(
            opis_id=42, name="Truck Stop", address="Highway Exit", city="Test City",
            state="MO", rack_id=1, latitude=39, longitude=-94,
        )
        price = FuelPrice.objects.create(station=station, retail_price=Decimal("3.40"))
        both_lookups_started = Barrier(2)

        def geocode_together(location):
            both_lookups_started.wait(timeout=5)
            return geocode_test_location(location)

        mock_providers(http, geocode=geocode_together)

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 200)
        requests = [call.args[0] for call in http.call_args_list]
        self.assertEqual(len(requests), 3)
        self.assertEqual(
            [urlsplit(request.full_url).hostname for request in requests],
            ["photon.komoot.io", "photon.komoot.io", "router.project-osrm.org"],
        )
        queries = [parse_qs(urlsplit(request.full_url).query) for request in requests[:2]]
        self.assertCountEqual([query["q"][0] for query in queries], self.locations.values())
        for query in queries:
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

        FuelPrice.objects.filter(pk=price.pk).update(retail_price=Decimal("3.60"))
        cache.set(OSRM_RATE_LIMIT_KEY, True, timeout=60)
        cached_response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(cached_response.status_code, 200)
        self.assertEqual(cached_response.json()["map"], payload["map"])
        self.assertEqual(cached_response.json()["fuel_purchase_cost_usd"], "36.00")
        self.assertEqual(http.call_count, 3)

    @patch("routing.route_provider.urlopen")
    def test_rejects_locations_outside_the_us_before_routing(self, http):
        mock_providers(http)
        for field in self.locations:
            with self.subTest(field=field):
                cache.clear()
                http.reset_mock()
                response = self.client.post(
                    reverse("route"), {**self.locations, field: "Toronto, Canada"}, format="json"
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
                urls = [urlsplit(call.args[0].full_url) for call in http.call_args_list]
                self.assertEqual([url.hostname for url in urls], ["photon.komoot.io"] * 2)
                queries = [parse_qs(url.query) for url in urls]
                foreign_query = next(query for query in queries if query["q"] == ["Toronto, Canada"])
                self.assertNotIn("countrycode", foreign_query)

    @patch("routing.route_provider.urlopen")
    def test_reuses_cached_route_for_equivalent_location_text(self, http):
        mock_providers(http, route=lambda: driving_route(80467.2))
        first_response = self.client.post(reverse("route"), self.locations, format="json")
        cache.set(OSRM_RATE_LIMIT_KEY, True, timeout=60)

        second_response = self.client.post(
            reverse("route"), {"start": "  GOODLAND,  ks ", "finish": "st. louis, mo"}, format="json"
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(first_response.json(), second_response.json())

        reverse_response = self.client.post(
            reverse("route"), {"start": self.locations["finish"], "finish": self.locations["start"]}, format="json"
        )
        self.assertEqual(reverse_response.status_code, 429)
        self.assertEqual(http.call_count, 3)

        caches["routes"].clear()
        cache.delete(OSRM_RATE_LIMIT_KEY)
        refreshed_response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(refreshed_response.status_code, 200)
        self.assertEqual(refreshed_response.json(), first_response.json())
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
        mock_providers(http)

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["map"]["features"][0]["geometry"]["type"], "LineString")

    @patch("routing.route_provider.urlopen")
    def test_handles_an_osrm_no_route_response(self, http):
        def no_route():
            raise HTTPError(
                "https://router.project-osrm.org", 400, "Bad request", {},
                upstream_json({"code": "NoRoute"}),
            )

        mock_providers(http, route=no_route)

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

                def rate_limited(location):
                    raise HTTPError(
                        "https://photon.komoot.io", 429, "Too many requests", headers, BytesIO()
                    )

                mock_providers(http, geocode=rate_limited)

                response = self.client.post(reverse("route"), self.locations, format="json")

                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers["Retry-After"], retry_after)
                self.assertEqual(http.call_count, 2)

    @patch("routing.route_provider.time", return_value=1735689600)
    @patch("routing.route_provider.urlopen")
    def test_converts_osrm_retry_date_to_seconds(self, http, clock):
        def rate_limited():
            raise HTTPError(
                "https://router.project-osrm.org", 429, "Too many requests",
                {"Retry-After": formatdate(clock.return_value + 30, usegmt=True)}, BytesIO(),
            )

        mock_providers(http, route=rate_limited)

        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "30")

    @patch("routing.route_provider.urlopen", side_effect=TimeoutError)
    def test_handles_provider_failure(self, http):
        response = self.client.post(reverse("route"), self.locations, format="json")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(http.call_count, 2)
