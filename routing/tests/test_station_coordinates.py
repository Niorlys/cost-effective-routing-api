from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from routing.models import FuelStation
from routing.utils.geocode_stations import (
    FuelPoint,
    Location,
    Station,
    census_locations,
    match_osm_locations,
)
from routing.utils.load_station_coordinates import load_station_coordinates


class GeocodingTests(SimpleTestCase):
    def test_keeps_only_exact_census_matches_and_reuses_batch_results(self):
        stations = {
            1: Station("12 Main Street", "Test City", "KS"),
            2: Station("18 Main Street", "Test City", "KS"),
            3: Station("I-44, EXIT 200", "Test City", "KS"),
        }
        with TemporaryDirectory() as directory, patch("routing.utils.geocode_stations.urlopen") as request:
            path = Path(directory) / "census-results.csv"
            path.write_text(
                '1,input,Match,Exact,12 MAIN ST,"-97.5,39.0"\n'
                '2,input,Match,Non_Exact,18 MAIN ST,"-97.6,39.0"\n'
                '3,input,Match,Exact,NOT A STREET ADDRESS,"-97.7,39.0"\n',
                encoding="utf-8",
            )

            self.assertEqual(census_locations(stations, path), {1: Location(39, -97.5, "us_census", "12 MAIN ST")})
            request.assert_not_called()

    def test_prefers_the_matching_store_number_and_uses_the_actual_fuel_point(self):
        stations = {1: Station("I-70 EXIT 125", "Test City", "KS", {"PILOT #42"})}
        actual = Location(39.04, -97.02, "openstreetmap", "node/1")
        other = Location(39.01, -97.01, "openstreetmap", "node/2")
        points = {
            ("chain", "pilot"): [
                FuelPoint(actual, "test city", "KS", frozenset({"42"})),
                FuelPoint(other, "test city", "KS", frozenset({"43"})),
            ]
        }

        self.assertEqual(match_osm_locations(stations, points, {("KS", "test city"): [(39, -97)]}), {1: actual})

    def test_leaves_an_ambiguous_match_without_coordinates(self):
        stations = {1: Station("I-70 EXIT 125", "Test City", "KS", {"PILOT #42"})}
        points = {
            ("chain", "pilot"): [
                FuelPoint(Location(39.02, -97, "openstreetmap", "node/1"), "test city", "KS", frozenset()),
                FuelPoint(Location(39.08, -97, "openstreetmap", "node/2"), "test city", "KS", frozenset()),
            ]
        }

        self.assertEqual(match_osm_locations(stations, points, {("KS", "test city"): [(39, -97)]}), {})


class LoadStationCoordinatesTests(TestCase):
    def setUp(self):
        self.station = FuelStation.objects.create(
            opis_id=1, name="Pilot", address="Highway Exit", city="Test City", state="KS", rack_id=1,
        )

    def test_reloading_coordinates_preserves_station_data(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "coordinates.csv"
            path.write_text("opis_id,latitude,longitude,source\n1,39.04,-97.02,openstreetmap\n", encoding="utf-8")

            self.assertEqual(load_station_coordinates(path), 1)
            self.assertEqual(load_station_coordinates(path), 1)

        self.station.refresh_from_db()
        self.assertEqual((self.station.latitude, self.station.longitude), (39.04, -97.02))
        self.assertEqual(self.station.name, "Pilot")
        self.assertEqual(FuelStation.objects.count(), 1)

    def test_an_unknown_station_id_prevents_partial_updates(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "coordinates.csv"
            path.write_text(
                "opis_id,latitude,longitude,source\n1,39.04,-97.02,openstreetmap\n2,40,-96,us_census\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Unknown U.S. station IDs"):
                load_station_coordinates(path)

        self.station.refresh_from_db()
        self.assertIsNone(self.station.latitude)
