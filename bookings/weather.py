import json
from datetime import UTC, datetime, timedelta
from gzip import GzipFile
from math import isfinite
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zlib import error as CompressionError

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_http_date_safe

from .models import WeatherSnapshot


FORECAST_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
REQUEST_INTERVAL = timedelta(hours=3)
FORECAST_HORIZON = timedelta(hours=24)
MAX_RESPONSE_BYTES = 512 * 1024


def snapshot_for(cottage):
    return WeatherSnapshot.objects.filter(
        latitude=cottage.weather_latitude, longitude=cottage.weather_longitude,
    ).first()


def forecast_datetime(value):
    try:
        timestamp = parse_datetime(value)
    except (TypeError, ValueError):
        return None
    return timestamp if timestamp and timezone.is_aware(timestamp) else None


def forecast_number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def parse_forecast(payload, now):
    properties = payload["properties"]
    updated = forecast_datetime(properties["meta"]["updated_at"])
    if updated is None:
        raise ValueError("Missing weather forecast timestamp")
    rows = []
    for item in properties["timeseries"]:
        timestamp = forecast_datetime(item["time"])
        if timestamp is None or not now <= timestamp <= now + 2 * FORECAST_HORIZON:
            continue
        data = item["data"]
        instant = data["instant"]["details"]
        temperature = forecast_number(instant.get("air_temperature"))
        wind = forecast_number(instant.get("wind_speed"))
        precipitation = forecast_number(data.get("next_1_hours", {}).get("details", {}).get("precipitation_amount"))
        if temperature is not None or wind is not None:
            rows.append({
                "time": timestamp.astimezone(UTC).isoformat(),
                "temperature": temperature,
                "wind": wind,
                "precipitation": precipitation,
            })
    if not rows:
        raise ValueError("No upcoming weather forecast")
    return updated, sorted(rows, key=lambda row: row["time"])


def next_request_time(headers, now):
    minimum = now + REQUEST_INTERVAL
    for name in ("Expires", "Retry-After"):
        value = headers.get(name, "")
        if name == "Retry-After" and value.isascii() and value.isdigit() and len(value) <= 9:
            minimum = max(minimum, now + timedelta(seconds=int(value)))
        else:
            timestamp = parse_http_date_safe(value)
            if timestamp is not None:
                minimum = max(minimum, datetime.fromtimestamp(timestamp, tz=UTC))
    return minimum


def upcoming_forecast(snapshot, now):
    if snapshot is None:
        return []
    rows = []
    next_time = now
    for row in snapshot.forecast:
        timestamp = forecast_datetime(row["time"])
        if timestamp is not None and next_time <= timestamp <= now + FORECAST_HORIZON:
            rows.append({**row, "time": timestamp})
            next_time = timestamp + timedelta(hours=6)
    return rows


def refresh_forecast(cottage):
    contact = settings.BOSOGO_WEATHER_CONTACT_EMAIL
    if not contact or cottage.weather_latitude is None or cottage.weather_longitude is None:
        return "unconfigured"
    with transaction.atomic():
        snapshot, _ = WeatherSnapshot.objects.select_for_update().get_or_create(
            latitude=cottage.weather_latitude, longitude=cottage.weather_longitude,
        )
        now = timezone.now()
        if snapshot.next_request_at and snapshot.next_request_at > now:
            return "cached"
        # Reserve the request window before doing I/O so all web workers share the throttle.
        snapshot.next_request_at = now + REQUEST_INTERVAL
        snapshot.save(update_fields=["next_request_at"])

    query = urlencode({"lat": f"{snapshot.latitude:.4f}", "lon": f"{snapshot.longitude:.4f}"})
    headers = {
        "User-Agent": f"BosoGo/4.0 {contact}",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if snapshot.last_modified:
        headers["If-Modified-Since"] = snapshot.last_modified
    request = Request(f"{FORECAST_URL}?{query}", headers=headers)
    updates = {}
    outcome = "unavailable"
    try:
        with urlopen(request, timeout=4) as response:
            now = timezone.now()
            updates["next_request_at"] = next_request_time(response.headers, now)
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                with GzipFile(fileobj=response) as stream:
                    raw = stream.read(MAX_RESPONSE_BYTES + 1)
            else:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Oversized weather forecast response")
            updated, rows = parse_forecast(json.loads(raw), now)
            updates.update(source_updated_at=updated, checked_at=now, forecast=rows,
                           last_modified=response.headers.get("Last-Modified", "")[:100])
            outcome = "updated"
    except HTTPError as error:
        with error:
            now = timezone.now()
            updates["next_request_at"] = next_request_time(error.headers, now)
            if error.code == 304 and snapshot.forecast:
                updates["checked_at"] = now
                outcome = "updated"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, EOFError, OverflowError, CompressionError):
        pass
    if updates:
        WeatherSnapshot.objects.filter(pk=snapshot.pk).update(**updates)
    return outcome
