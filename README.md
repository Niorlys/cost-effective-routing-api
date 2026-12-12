# Cost-Effective Routing API

## Run with Docker

From the repository root, start the API with Docker Compose.

```bash
docker compose up --build
```

The API is available at `http://127.0.0.1:8000/api/route/`. The image pins Python and `uv` by digest and uses `uv pip sync` to install the versions in `requirements.txt`.

The build prepares SQLite using the bundled fuel prices and station coordinates. Docker copies that database into the `routing-data` volume on the first start. Later starts apply migrations to the existing database. The volume persists across `docker compose down` and container recreation.

## Load fuel prices

For a fresh checkout, create a virtual environment from the repository root using Python 3.12 or newer. If the project environment is already set up, activate it and skip the installation commands.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

With the environment active, apply the migrations and run the importer as a Python module from the repository root.

```bash
python manage.py migrate
python -m routing.utils.load_fuel_prices
python -m routing.utils.load_station_coordinates
```

The default input is `data/fuel-prices-for-be-assessment.csv`. A different path to the same CSV can be passed as an argument.

```bash
python -m routing.utils.load_fuel_prices /path/to/fuel-prices-for-be-assessment.csv
```

The price file loads 6,738 stations and 8,023 distinct station-price pairs into `db.sqlite3`. Rerunning the import with the same file does not create duplicates. The coordinate loader updates stations by OPIS Truckstop ID from `data/fuel-station-coordinates.csv` using only local files.

## Station coordinate coverage

The bundled coordinate file covers **1,360 of the 6,626 U.S. stations (20.5%)**. It includes 1,357 matches to OpenStreetMap fuel features and three exact matches from the U.S. Census Geocoder.

Many addresses in the source CSV describe highway exits or intersections. Only five stations met the batch script's street-address filter for Census. For OpenStreetMap, the script uses the station name or chain, the branch number when available, and the city and state. It leaves ambiguous matches and stations known only by their city without coordinates.

The planner optimizes purchases among geocoded stations near the route, so cheaper stops may be missing from the plan. On routes with sparse coverage, a leg may exceed the vehicle's 500-mile range using the available stations. In that case the API returns HTTP `422` with the route map and an explanation.

To regenerate the file, install `pyarrow` and `shapely` for the preparation step and download the [OpenPOIs OSM amenity extract](https://data.source.coop/henryspatialanalysis/openpois/2026-10-22-v1/osm-parquet/primary_tag=amenity/part-0.parquet) and the [2026 Census places Gazetteer](https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_place_national.zip). Then run the following command with paths to the downloaded files.

```bash
python -m routing.utils.geocode_stations \
  --osm-parquet /path/to/osm-amenity.parquet \
  --places-zip /path/to/census-places.zip \
  --census-results /path/to/census-results.csv
```

The preparation command submits one [Census batch request](https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html) for complete street addresses when the results file is absent. Subsequent runs can reuse the results file. Coordinates derived from [OpenStreetMap](https://www.openstreetmap.org/copyright) are © OpenStreetMap contributors and licensed under ODbL. The OpenStreetMap extract is distributed by [OpenPOIs](https://source.coop/henryspatialanalysis/openpois).

## Plan a route

Start Django with `python manage.py runserver`, then send two U.S. city names with their states, or street addresses.

```bash
curl -X POST http://127.0.0.1:8000/api/route/ \
  -H 'Content-Type: application/json' \
  -d '{"start":"Boston, MA","finish":"Providence, RI"}'
```

The API uses [Photon](https://github.com/komoot/photon#demo-server) to resolve the two locations concurrently and [OSRM](https://github.com/Project-OSRM/osrm-backend/wiki/Demo-server) to calculate the driving route. Both demos work without an API key. Locations ending in a U.S. state abbreviation are searched within the United States. Successful geocodes are cached for 24 hours. Successful OSRM routes are cached for one hour by their ordered pair of coordinates. The fuel plan uses the prices in the database on every request.

Both in-memory caches are local to each Django process and reset on restart. The route cache holds up to 64 entries and evicts routes independently of geocodes. The default cache enforces the OSRM demo's one-request-per-second limit for requests that need a new route. The API returns HTTP `429` with `Retry-After` when the local limit is reached or an upstream provider is rate-limited.

The response includes the driving distance, fuel totals, and the planned purchases. The `map` field is a GeoJSON `FeatureCollection` with the route line and a point for each fuel stop. The Boston example fits within the starting tank's range. For a longer example, use `Chicago, IL` and `Dallas, TX` after loading the bundled coordinates. When a route exists but the available stations cannot cover it, the API returns HTTP `422` with the route map and an explanation.

Run `python manage.py test` to check the endpoint with simulated provider responses and no network access.

## Fuel planning assumptions

- The vehicle starts with a full 50-gallon tank. At 10 miles per gallon, that gives it a range of 500 miles. The plan assumes no minimum fuel reserve at arrival.
- `fuel_consumed_gallons` is the total driving distance in miles divided by 10.
- `fuel_purchase_cost_usd` is the sum of the planned gallons purchased at each stop multiplied by that station's price per gallon from the CSV. The total covers purchases during the trip. The purchase price of the fuel already in the tank is unknown.

For a 600-mile trip, the vehicle consumes 60 gallons. With a full tank at departure, it can stop at mile 400 and buy 10 gallons at $3.40 per gallon to reach the destination. The planned purchases cost $34.00.

The planner uses geocoded U.S. stations within two miles of the route by default. Proximity is measured from the route geometry, and fuel calculations use the base route distance without detours. For a station with several distinct prices in the CSV, the planner uses their median.
