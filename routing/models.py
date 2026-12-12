from django.db import models


class FuelStation(models.Model):
    opis_id = models.PositiveIntegerField(primary_key=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=2)
    rack_id = models.PositiveIntegerField()
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(latitude__isnull=True, longitude__isnull=True)
                    | models.Q(
                        latitude__isnull=False,
                        longitude__isnull=False,
                        latitude__gte=-90,
                        latitude__lte=90,
                        longitude__gte=-180,
                        longitude__lte=180,
                    )
                ),
                name="valid_fuel_station_coordinates",
            )
        ]


class FuelPrice(models.Model):
    station = models.ForeignKey(
        FuelStation, on_delete=models.CASCADE, related_name="prices"
    )
    retail_price = models.DecimalField(max_digits=12, decimal_places=8)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["station", "retail_price"], name="unique_fuel_price_per_station"
            )
        ]
