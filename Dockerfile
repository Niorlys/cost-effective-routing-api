FROM ghcr.io/astral-sh/uv:0.13.14-python3.12-trixie-slim@sha256:ec365a157f39e482cbff2db6d2c1959e05ae253afcf06ee75fe9f18028b6dfc8

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SQLITE_PATH=/var/lib/routing/db.sqlite3

COPY requirements.txt ./
RUN uv pip sync --system --strict --no-cache requirements.txt

COPY manage.py ./
COPY config/ config/
COPY routing/ routing/
COPY data/ data/

RUN mkdir -p /var/lib/routing \
    && python manage.py migrate --noinput \
    && python -m routing.utils.load_fuel_prices \
    && python -m routing.utils.load_station_coordinates \
    && chown -R 10001:10001 /var/lib/routing

USER 10001:10001
EXPOSE 8000

CMD ["sh", "-ec", "python manage.py migrate --noinput && exec python manage.py runserver 0.0.0.0:8000 --noreload"]
