from decimal import Decimal

from django.test import SimpleTestCase

from routing.fuel_optimizer import FuelCandidate, NoFeasibleFuelPlan, optimize_fuel_stops


class FuelOptimizerTests(SimpleTestCase):
    def test_full_tank_covers_500_miles_without_purchases(self):
        plan = optimize_fuel_stops(Decimal("500"), ())

        self.assertEqual(plan.fuel_stops, ())
        self.assertEqual(plan.fuel_consumed_gallons, Decimal("50"))
        self.assertEqual(plan.fuel_purchase_cost_usd, Decimal("0.00"))

    def test_buys_more_at_the_cheaper_stop_then_only_enough_to_arrive(self):
        candidates = [
            FuelCandidate(3, Decimal("800"), Decimal("4")),
            FuelCandidate(1, Decimal("300"), Decimal("4")),
            FuelCandidate(2, Decimal("400"), Decimal("3")),
        ]

        plan = optimize_fuel_stops(Decimal("1100"), candidates)

        self.assertEqual(
            [(stop.station_id, stop.gallons_purchased) for stop in plan.fuel_stops],
            [(2, Decimal("40")), (3, Decimal("20"))],
        )
        self.assertEqual(plan.fuel_consumed_gallons, Decimal("110"))
        self.assertEqual(plan.fuel_purchase_cost_usd, Decimal("200.00"))

    def test_rejects_a_gap_larger_than_the_tank_range(self):
        routes = (
            ("before the first station", "700", ("501",)),
            ("between stations", "1000", ("400", "901")),
            ("after the last station", "901", ("400",)),
        )
        for gap_location, total_miles, station_miles in routes:
            candidates = [
                FuelCandidate(station_id, Decimal(mile), Decimal("3"))
                for station_id, mile in enumerate(station_miles, start=1)
            ]
            with self.subTest(gap=gap_location), self.assertRaises(NoFeasibleFuelPlan):
                optimize_fuel_stops(Decimal(total_miles), candidates)

    def test_accepts_legs_of_exactly_500_miles(self):
        station = FuelCandidate(1, Decimal("500"), Decimal("3"))

        plan = optimize_fuel_stops(Decimal("1000"), [station])

        (stop,) = plan.fuel_stops
        self.assertEqual(stop.gallons_purchased, Decimal("50"))
        self.assertEqual(plan.fuel_purchase_cost_usd, Decimal("150.00"))
