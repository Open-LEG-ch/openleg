# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deployment-wide public weather cache. Owner requests never fetch upstream."""

import hashlib
import io
import json
import logging
import re
import ssl
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.client import HTTPSConnection
from socket import SHUT_RDWR
from threading import Timer
from typing import Any
from urllib.parse import urlsplit

import cache
import database as db
import public_data_quality as quality
import solar_forecast as forecast

logger = logging.getLogger(__name__)

COLLECTION_URL = "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-local-forecasting"
ITEMS_URL = COLLECTION_URL + "/items?limit=3&sortby=-id"
POINTS_NAME = "ogd-local-forecasting_meta_point.csv"
KEY_PREFIX = "openleg:solar-forecast:"
PUBLISHED = KEY_PREFIX + "published"
LEASE = "openleg:solar-forecast:refresh-lease"
ATTEMPT = "openleg:solar-forecast:attempt"
CACHE_SECONDS = 4 * 3600
PUBLISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
local previous = redis.call('GET', KEYS[2])
local incoming = cjson.decode(ARGV[2])
if previous then
  local ok, decoded = pcall(cjson.decode, previous)
  if ok and decoded.released_at and decoded.released_at > incoming.released_at then return -1 end
end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""
RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


def point_key(version: str, kind: int, identifier: int) -> str:
    return f"{KEY_PREFIX}{version}:{kind}:{identifier}"


def _download(url: str, limit: int) -> bytes:
    """Fixed official host, verified TLS, no proxies or redirects, bounded body."""
    allowed = url in {
        COLLECTION_URL,
        ITEMS_URL,
        forecast.SOURCE_PREFIX + POINTS_NAME,
    } or re.fullmatch(
        re.escape(forecast.SOURCE_PREFIX)
        + r"\d{8}-ch/vnut12\.lssw\.\d{12}\.gre000h0\.csv",
        url,
    )
    if not allowed:
        raise forecast.ForecastError("invalid_forecast_url")
    parsed = urlsplit(url)
    deadline = time.monotonic() + 20
    connection = HTTPSConnection(
        "data.geo.admin.ch", timeout=5, context=ssl.create_default_context()
    )
    watchdog = None
    try:
        connection.connect()
        sock = connection.sock
        assert sock is not None

        def expire():
            try:
                sock.shutdown(SHUT_RDWR)
            except OSError:
                pass

        watchdog = Timer(max(0, deadline - time.monotonic()), expire)
        watchdog.daemon = True
        watchdog.start()
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        connection.request("GET", target, headers={"Accept-Encoding": "identity"})
        with connection.getresponse() as response:
            if (
                response.status != 200
                or response.headers.get("Content-Encoding", "identity") != "identity"
            ):
                raise forecast.ForecastError("invalid_forecast_response")
            if int(response.headers.get("Content-Length", "0")) > limit:
                raise forecast.ForecastError("forecast_download_too_large")
            # CPython's BytesIO.getvalue() returns its buffer instead of a copy,
            # so a 30 MB radiation CSV is held once, not twice.
            body = io.BytesIO()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                chunk = response.read1(min(8192, limit + 1 - body.tell()))
                if not chunk:
                    break
                body.write(chunk)
                if body.tell() > limit:
                    raise forecast.ForecastError("forecast_download_too_large")
        if time.monotonic() >= deadline:
            raise TimeoutError()
        return body.getvalue()
    finally:
        if watchdog is not None:
            watchdog.cancel()
        connection.close()


def _checked(download, url: str, checksum: str, limit: int) -> bytes:
    if not isinstance(checksum, str) or not re.fullmatch(r"1220[0-9a-f]{64}", checksum):
        raise forecast.ForecastError("invalid_forecast_checksum")
    body = download(url, limit)
    if len(body) > limit or hashlib.sha256(body).hexdigest() != checksum[4:]:
        raise forecast.ForecastError("forecast_checksum_mismatch")
    return body


def refresh(
    *, now: datetime | None = None, redis_client=None, download=None
) -> dict[str, Any]:
    """One scheduled attempt per 15 minutes; publish a complete generation last."""
    now = now or datetime.now(UTC)
    token = uuid.uuid4().hex
    client = None
    held = False
    stage = "cache"
    try:
        client = redis_client if redis_client is not None else cache._get_redis()
        if not client.set(LEASE, token, nx=True, ex=120):
            return {"state": "busy"}
        held = True
        stage = "release reconciliation"
        outcome = _reconcile_release(client, token, now)
        if outcome in {"ok", "busy"}:
            return {"state": "updated" if outcome == "ok" else "busy"}
        stage = "cache"
        if not client.set(ATTEMPT, "1", nx=True, ex=840):
            return {"state": "cooldown"}
        get = download or _download
        stage = "metadata"
        collection = json.loads(get(COLLECTION_URL, 2 * 1024 * 1024))
        items = json.loads(get(ITEMS_URL, 2 * 1024 * 1024))
        release = forecast.select_release(items, now)
        if (
            release is None
            or forecast.release_state(release.released_at, now) != "current"
        ):
            return {"state": "unavailable"}
        metadata = collection["assets"][POINTS_NAME]
        points_url = forecast.SOURCE_PREFIX + POINTS_NAME
        if metadata["href"] != points_url:
            raise forecast.ForecastError("invalid_point_metadata_url")
        if not isinstance(metadata["file:checksum"], str) or not re.fullmatch(
            r"1220[0-9a-f]{64}", metadata["file:checksum"]
        ):
            raise forecast.ForecastError("invalid_forecast_checksum")
        version = (
            release.released_at.strftime("%Y%m%d%H%M")
            + "-"
            + release.sha256
            + "-"
            + metadata["file:checksum"][4:]
        )
        existing = _published_header(client)
        if (
            existing.get("version") == version
            and existing.get("released_at") == release.released_at.isoformat()
            and isinstance(existing.get("points"), list)
            and 0 < len(existing["points"]) <= 10_000
        ):
            try:
                keys = [
                    point_key(version, point[0], point[1])
                    for point in existing["points"]
                ]
            except (TypeError, IndexError):
                keys = []
            if keys and sum(
                client.exists(*keys[index : index + 500])
                for index in range(0, len(keys), 500)
            ) == len(keys):
                return {"state": "unchanged"}
        stage = "points"
        points = forecast.parse_points(
            _checked(get, points_url, metadata["file:checksum"], 2 * 1024 * 1024)
        )
        stage = "radiation"
        radiation = forecast.parse_radiation(
            _checked(
                get, release.source_url, "1220" + release.sha256, forecast.MAX_CSV_BYTES
            ),
            release.released_at,
        )
        selected = [point for point in points if point.point_type_id == 2]
        header = {
            "version": version,
            "released_at": release.released_at.isoformat(),
            "source_url": release.source_url,
            "points": [
                [
                    point.point_type_id,
                    point.point_id,
                    point.name,
                    point.latitude,
                    point.longitude,
                ]
                for point in selected
            ],
        }
        stage = "plausibility"
        if str(existing.get("released_at", "")) > header["released_at"]:
            return {"state": "unchanged"}

        def held_payload():
            return {
                "header": header,
                "series": list(_point_series(header["points"], radiation)),
            }

        with db.public_data_transaction() as cur:
            held_batch = quality.held_delivery(
                cur, "solar_forecast", "CH", held_payload, delivery_id=version
            )
            if held_batch is None:
                rule = _forecast_rule(
                    header["points"], radiation, existing.get("points"), now
                )
                if rule:
                    held_batch = quality.hold(
                        cur,
                        "solar_forecast",
                        "CH",
                        rule,
                        existing.get("version") or "",
                        held_payload(),
                    )
        if held_batch is not None:
            batch = quality.alert(held_batch)
            return {"state": "held", "hold": batch}

        stage = "publication"
        published = _publish(
            client, token, header, _point_series(header["points"], radiation)
        )
        return {
            "state": "updated"
            if published == 1
            else "unchanged"
            if published == -1
            else "unavailable"
        }
    except Exception as exc:
        logger.warning(
            "Solar forecast refresh failed at %s (%s)", stage, type(exc).__name__
        )
        return {"state": "unavailable"}
    finally:
        if held and client is not None:
            try:
                client.eval(RELEASE, 1, LEASE, token)
            except Exception:
                logger.debug("Forecast refresh lease cleanup failed")


def _published_header(client):
    raw = client.get(PUBLISHED)
    if raw is not None and len(raw) <= 2 * 1024 * 1024:
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            logger.debug("Replacing malformed forecast cache header")
        else:
            if isinstance(decoded, dict):
                return decoded
    return {}


def _forecast_rule(points, radiation, previous_points, now):
    max_radiation = quality.limit("FORECAST_MAX_W_M2")
    min_hours = quality.limit("FORECAST_MIN_HOURS")
    incomplete_pct = quality.limit("FORECAST_INCOMPLETE_PCT")
    if not points:
        return "forecast_coverage"
    try:
        previous_ids = {
            (kind, identifier) for kind, identifier, *_ in previous_points or []
        }
    except (TypeError, ValueError):
        # A malformed legacy cache header supplies no comparison baseline.
        previous_ids = set()
    current_ids = {(kind, identifier) for kind, identifier, *_ in points}
    if len(previous_ids - current_ids) * 100 > len(previous_ids) * incomplete_pct:
        return "record_count_drop"
    start = now.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=24)
    incomplete = 0
    for identity in current_ids:
        values = radiation.get(identity, [])
        if any(reading.radiation_w_m2 > max_radiation for reading in values):
            return "forecast_range"
        if sum(start < reading.ends_at <= end for reading in values) < min_hours:
            incomplete += 1
    if incomplete * 100 > len(points) * incomplete_pct:
        return "forecast_coverage"
    return None


def _point_series(points, radiation):
    for kind, identifier, *_ in points:
        yield [
            [reading.ends_at.isoformat(), str(reading.radiation_w_m2)]
            for reading in radiation.get((kind, identifier), [])
        ]


def _publish(client, token, header, series):
    pipeline = client.pipeline(transaction=False)
    for index, (point, values) in enumerate(
        zip(header["points"], series, strict=True), 1
    ):
        pipeline.set(
            point_key(header["version"], point[0], point[1]),
            json.dumps(values),
            ex=CACHE_SECONDS,
        )
        if index % 500 == 0:
            pipeline.execute()
    pipeline.execute()
    return client.eval(
        PUBLISH, 2, LEASE, PUBLISHED, token, json.dumps(header), CACHE_SECONDS
    )


def _reconcile_release(client, token, now, *, batch_id=None):
    with db.public_data_transaction() as cur:
        intent = db.get_forecast_release_intent(cur)
        if batch_id is not None and (intent is None or intent["id"] != batch_id):
            batch = db.get_public_data_hold(cur, batch_id)
            return "ok" if batch["decision"] == "released" else "conflict"
        if intent is None:
            return None

        quality.remember_delivery_id(cur, intent)
        payload = intent["payload"]
        header = payload["header"]
        current_version = _published_header(client).get("version") or ""
        already_visible = current_version == header["version"]
        can_publish = (
            current_version == intent["baseline"]
            and forecast.release_state(
                datetime.fromisoformat(header["released_at"]), now
            )
            == "current"
        )
        # Older intents have no marker and may already have reached Redis.
        may_have_published = intent["forecast_release_attempted"] is not False
        if already_visible or not can_publish:
            if not already_visible and not may_have_published:
                db.set_forecast_release_intent(cur, intent["id"], None)
                return "conflict"
            db.decide_public_data_hold(
                cur, intent["id"], "released", intent["forecast_release_by"], None
            )
            return "ok" if already_visible else "audited"

        db.set_forecast_release_attempt(cur, intent["id"], True, token=token)

    # Commit the marker before writing Redis. Lock this attempt until its
    # result is recorded so another worker cannot reconcile a known rejection.
    with db.public_data_transaction() as cur:
        batch = db.get_public_data_hold(cur, intent["id"], lock=True)
        if batch["decision"] == "released":
            return "ok"
        if batch["forecast_release_token"] != token:
            return "conflict"
        published = _publish(client, token, header, payload["series"])
        if published == 0:
            db.set_forecast_release_attempt(
                cur, intent["id"], intent["forecast_release_attempted"]
            )
            return "busy"
        if published == -1 and not may_have_published:
            db.set_forecast_release_intent(cur, intent["id"], None)
            return "conflict"
        db.decide_public_data_hold(
            cur, intent["id"], "released", intent["forecast_release_by"], None
        )
    return "ok" if published == 1 else "audited"


def release_held(batch_id):
    """Finish a durable approval under the refresh lease."""
    client = cache._get_redis()
    token = uuid.uuid4().hex
    if not client.set(LEASE, token, nx=True, ex=120):
        return "busy"
    try:
        outcome = _reconcile_release(
            client, token, datetime.now(UTC), batch_id=batch_id
        )
        return "ok" if outcome == "audited" else outcome
    finally:
        try:
            client.eval(RELEASE, 1, LEASE, token)
        except Exception:
            logger.debug("Forecast review lease cleanup failed")


def view(
    latitude, longitude, *, now: datetime | None = None, redis_client=None
) -> dict[str, Any]:
    """Read cached public data only; coordinates remain within this deployment."""
    now = now or datetime.now(UTC)
    try:
        client = redis_client if redis_client is not None else cache._get_redis()
        raw = client.get(PUBLISHED)
        if raw is None or len(raw) > 2 * 1024 * 1024:
            return {"state": "unavailable"}
        header = json.loads(raw)
        released_at = datetime.fromisoformat(header["released_at"])
        stamp = released_at.strftime("%Y%m%d%H%M")
        expected_url = (
            f"{forecast.SOURCE_PREFIX}{stamp[:8]}-ch/vnut12.lssw.{stamp}.gre000h0.csv"
        )
        if (
            released_at.utcoffset() != timedelta(0)
            or header["source_url"] != expected_url
            or not re.fullmatch(
                stamp + r"-[0-9a-f]{64}-[0-9a-f]{64}", header["version"]
            )
            or not isinstance(header["points"], list)
            or len(header["points"]) > 10_000
        ):
            return {"state": "unavailable"}
        state = forecast.release_state(released_at, now)
        if state != "current":
            return {"state": state}
        points = [forecast.Point(*row) for row in header["points"]]
        located = forecast.nearest_point(points, float(latitude), float(longitude))
        if located is None:
            return {"state": "unavailable"}
        point = located.point
        raw = client.get(
            point_key(header["version"], point.point_type_id, point.point_id)
        )
        if raw is None or len(raw) > 64 * 1024:
            return {"state": "unavailable"}
        rows = json.loads(raw)
        if not isinstance(rows, list) or len(rows) > 1000:
            return {"state": "unavailable"}
        values: dict[datetime, str] = {}
        for stamp, value in rows:
            end = datetime.fromisoformat(stamp)
            if (
                end.utcoffset() != timedelta(0)
                or end.minute
                or end.second
                or end.microsecond
                or not isinstance(value, str)
                or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", value)
                or (end in values and values[end] != value)
            ):
                return {"state": "unavailable"}
            values[end] = value
        first_end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        if not any(
            first_end <= end < first_end + timedelta(hours=24) for end in values
        ):
            return {"state": "unavailable"}
        intervals = []
        for offset in range(24):
            end = first_end + timedelta(hours=offset)
            start = end - timedelta(hours=1)
            intervals.append(
                {
                    "starts_at": start.isoformat(),
                    "ends_at": end.isoformat(),
                    "radiation_w_m2": values.get(end),
                    "local_label": start.astimezone(forecast.SWISS_TIME).strftime(
                        "%d.%m.%Y %H:%M %Z (%z)"
                    ),
                    "local_end_label": end.astimezone(forecast.SWISS_TIME).strftime(
                        "%d.%m.%Y %H:%M %Z (%z)"
                    ),
                }
            )
        return {
            "state": "current",
            "released_at": header["released_at"],
            "released_label": released_at.astimezone(forecast.SWISS_TIME).strftime(
                "%d.%m.%Y %H:%M %Z (%z)"
            ),
            "source_url": header["source_url"],
            "point_name": point.name,
            "distance_km": located.distance_km,
            "intervals": intervals,
        }
    except Exception:
        return {"state": "unavailable"}
