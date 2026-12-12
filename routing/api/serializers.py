from decimal import ROUND_HALF_UP

from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(max_length=200)
    finish = serializers.CharField(max_length=200)


class FuelStopSerializer(serializers.Serializer):
    station_id = serializers.IntegerField()
    name = serializers.CharField()
    mile = serializers.DecimalField(max_digits=12, decimal_places=2, rounding=ROUND_HALF_UP)
    price_per_gallon = serializers.DecimalField(
        max_digits=13, decimal_places=9, normalize_output=True
    )
    gallons_purchased = serializers.DecimalField(
        max_digits=12, decimal_places=3, rounding=ROUND_HALF_UP
    )


class RouteResponseSerializer(serializers.Serializer):
    distance_miles = serializers.DecimalField(
        max_digits=12, decimal_places=2, rounding=ROUND_HALF_UP
    )
    fuel_consumed_gallons = serializers.DecimalField(
        max_digits=12, decimal_places=3, rounding=ROUND_HALF_UP
    )
    fuel_purchase_cost_usd = serializers.DecimalField(max_digits=12, decimal_places=2)
    fuel_stops = FuelStopSerializer(many=True)
    map = serializers.JSONField()
