from decimal import Decimal

from django.test import TestCase

from routing.models import FuelPrice, FuelStation
from routing.services import plan_fuel_stops


class FuelPlanningTests(TestCase):
    def create_station(self, station_id, longitude, latitude, *prices, state="KS"):
        station = FuelStation.objects.create(
            opis_id=station_id,
            name="Truck stop",
            address="Highway exit",
            city="Test City",
            state=state,
            rack_id=1,
            longitude=longitude,
            latitude=latitude,
        )
        FuelPrice.objects.bulk_create(
            [FuelPrice(station=station, retail_price=Decimal(price)) for price in prices]
        )

    def test_filters_to_route_corridor_and_uses_median_station_price(self):
        self.create_station(1, -90, 34, "3.20", "3.60")
        self.create_station(2, -99, 38, "1.00")
        self.create_station(3, -90, 34, "1.00", state="ON")
        self.create_station(4, None, None, "1.00")
        self.create_station(5, -90, 33)
        coordinates = [(-100, 30), (-90, 30), (-90, 40)]

        with self.assertNumQueries(2):
            plan = plan_fuel_stops(coordinates, Decimal("600"))

        (stop,) = plan.fuel_stops
        self.assertEqual(stop.station_id, 1)
        self.assertAlmostEqual(stop.mile, Decimal("407.08"), places=2)
        self.assertEqual(stop.gallons_purchased, Decimal("10"))
        self.assertEqual(plan.fuel_purchase_cost_usd, Decimal("34.00"))

    def test_finds_stations_across_the_antimeridian(self):
        self.create_station(1, -179, 52, "3.00", state="AK")

        plan = plan_fuel_stops([(178, 52), (-176, 52)], Decimal("600"))

        (stop,) = plan.fuel_stops
        self.assertEqual(stop.station_id, 1)
        self.assertEqual(stop.mile, Decimal("300"))

    def test_rejects_a_negative_route_distance(self):
        with self.assertRaisesRegex(ValueError, "distance must be finite and nonnegative"):
            plan_fuel_stops([(-100, 30), (-90, 30)], Decimal("-1"))

    def test_rejects_a_route_with_one_coordinate(self):
        with self.assertRaisesRegex(ValueError, "at least two valid coordinates"):
            plan_fuel_stops([(-100, 30)], Decimal("600"))

    def test_rejects_zero_length_geometry_for_a_route_that_needs_fuel(self):
        coordinates = [(-100, 30), (-100, 30)]

        with self.assertRaisesRegex(ValueError, "geometry must cover a positive distance"):
            plan_fuel_stops(coordinates, Decimal("600"))
