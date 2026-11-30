"""Quota-limited, freshness-checked SiftingIO commodity candles."""

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import aiohttp

logger = logging.getLogger(__name__)

SIFTINGIO_BASE_URL = "https://api.sifting.io"
SIFTINGIO_BARS_URL = f"{SIFTINGIO_BASE_URL}/v1/hist/commodities/XAUUSD/bars"
SIFTINGIO_CANDLE_SOURCE = "siftingio_spot"
SIFTINGIO_SYMBOL = "XAUUSD"
SIFTINGIO_MONTHLY_PROVIDER_LIMIT = 10_000
# Reserve 10% because provider usage may include requests outside this bot.
SIFTINGIO_MONTHLY_REQUEST_LIMIT = 9_000
SIFTINGIO_MIN_REQUEST_INTERVAL = 13
SIFTINGIO_MAX_METADATA_AGE_SECONDS = 300
SIFTINGIO_MAX_MINUTE_CANDLE_AGE_SECONDS = 210
SIFTINGIO_MAX_REQUEST_ROWS = 2_000
SIFTINGIO_USAGE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "siftingio_usage.json")
)

SIFTINGIO_GROUPS = {
    "minute": {
        "interval": "1m",
        "refresh_seconds": 128,
        "bar_seconds": 60,
        "history_days": 7,
        "max_age_seconds": SIFTINGIO_MAX_MINUTE_CANDLE_AGE_SECONDS,
    },
    "hour": {
        "interval": "1h",
        "refresh_seconds": 18 * 60,
        "bar_seconds": 60 * 60,
        "history_days": 180,
        "max_age_seconds": 2 * 60 * 60,
    },
    "day": {
        "interval": "1d",
        "refresh_seconds": 60 * 60,
        "bar_seconds": 24 * 60 * 60,
        "history_days": 730,
        "max_age_seconds": 2 * 24 * 60 * 60,
    },
    "week": {
        "interval": "1w",
        "refresh_seconds": 24 * 60 * 60,
        "bar_seconds": 7 * 24 * 60 * 60,
        "history_days": 2_555,
        "max_age_seconds": 2 * 7 * 24 * 60 * 60,
    },
    "month": {
        "interval": "1mo",
        "refresh_seconds": 24 * 60 * 60,
        "bar_seconds": 31 * 24 * 60 * 60,
        "history_days": 5_475,
        "max_age_seconds": 2 * 31 * 24 * 60 * 60,
    },
}


@dataclass
class SiftingCandleSet:
    opens: list
    highs: list
    lows: list
    closes: list
    volumes: list
    timestamps: list
    fetched_at: float
    as_of: float
    interval: str
    symbol: str = "XAU/USD"

    def __len__(self):
        return len(self.closes)


_cache: Dict[str, SiftingCandleSet] = {}
_retry_at: Dict[str, float] = {}
_failure_count: Dict[str, int] = {}
_request_lock = asyncio.Lock()
_health_by_group: Dict[str, dict] = {}


def _month_key(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m")


def _next_month_timestamp(timestamp: float) -> float:
    current = datetime.fromtimestamp(timestamp, timezone.utc)
    if current.month == 12:
        first_next_month = datetime(current.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        first_next_month = datetime(
            current.year, current.month + 1, 1, tzinfo=timezone.utc
        )
    return first_next_month.timestamp()


def _set_health(status: str, group: str = None, reason: str = "") -> None:
    health = {
        "status": str(status),
        "reason": str(reason),
        "group": group,
        "updated_at": time.time(),
        "utc_month": _month_key(time.time()),
    }
    _health_by_group[str(group or "global")] = health


def set_health(status: str, group: str = None, reason: str = "") -> None:
    """Record an additional live-validation result from the analysis layer."""
    _set_health(status, group, reason)


def _empty_usage(month: str) -> dict:
    return {
        "utc_month": month,
        "requests_this_month": 0,
        "last_request_at": 0.0,
        "requests_by_group": {},
        "provider_quota_exhausted_month": "",
    }


def _read_usage(month: str) -> tuple[dict, bool]:
    try:
        with open(SIFTINGIO_USAGE_PATH, "r", encoding="utf-8") as usage_file:
            state = json.load(usage_file)
        if not isinstance(state, dict):
            raise ValueError("usage state is invalid")
    except FileNotFoundError:
        return _empty_usage(month), False
    except (OSError, ValueError, json.JSONDecodeError):
        return _empty_usage(month), True

    if state.get("utc_month") != month:
        return _empty_usage(month), False
    try:
        count = max(0, int(state.get("requests_this_month", 0)))
        last_request_at = max(0.0, float(state.get("last_request_at", 0.0)))
        raw_groups = state.get("requests_by_group", {})
        groups = (
            {str(group): max(0, int(value)) for group, value in raw_groups.items()}
            if isinstance(raw_groups, dict)
            else {}
        )
    except (TypeError, ValueError):
        return _empty_usage(month), True
    return {
        "utc_month": month,
        "requests_this_month": count,
        "last_request_at": last_request_at,
        "requests_by_group": groups,
        "provider_quota_exhausted_month": str(
            state.get("provider_quota_exhausted_month") or ""
        ),
    }, False


def _write_usage(state: dict) -> bool:
    temporary_path = f"{SIFTINGIO_USAGE_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(SIFTINGIO_USAGE_PATH), exist_ok=True)
        with open(temporary_path, "w", encoding="utf-8") as usage_file:
            json.dump(state, usage_file)
        os.replace(temporary_path, SIFTINGIO_USAGE_PATH)
        return True
    except OSError:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        return False


def get_siftingio_usage_snapshot(now: float = None) -> dict:
    current_time = float(now if now is not None else time.time())
    month = _month_key(current_time)
    state, state_error = _read_usage(month)
    count = state["requests_this_month"]
    return {
        "utc_month": month,
        "requests_this_month": count,
        "requests_by_group": state["requests_by_group"],
        "monthly_limit": SIFTINGIO_MONTHLY_REQUEST_LIMIT,
        "provider_monthly_limit": SIFTINGIO_MONTHLY_PROVIDER_LIMIT,
        "remaining": max(0, SIFTINGIO_MONTHLY_REQUEST_LIMIT - count),
        "limit_reached": count >= SIFTINGIO_MONTHLY_REQUEST_LIMIT,
        "provider_quota_exhausted": (
            state["provider_quota_exhausted_month"] == month
        ),
        "state_error": state_error,
    }


def get_siftingio_health_snapshot() -> dict:
    usage = get_siftingio_usage_snapshot()
    month = usage["utc_month"]
    if (
        usage["state_error"]
        or usage["limit_reached"]
        or usage.get("provider_quota_exhausted")
    ):
        reason = (
            "usage ledger unreadable"
            if usage["state_error"]
            else "provider reported monthly quota exhausted"
            if usage.get("provider_quota_exhausted")
            else "bot monthly safety limit reached"
        )
        return {**usage, "status": "quota_exhausted", "reason": reason,
                "group": None, "updated_at": time.time()}
    current_health = [
        health for health in _health_by_group.values()
        if health.get("utc_month") == month
    ]
    failures = [
        health for health in current_health
        if health.get("status") in {"unavailable", "temporarily_unavailable"}
    ]
    if failures:
        latest_failure = max(failures, key=lambda health: health["updated_at"])
        return {**usage, **latest_failure}
    if current_health:
        latest = max(current_health, key=lambda health: health["updated_at"])
        return {**usage, **latest}
    return {**usage, "status": "unknown", "reason": "", "group": None,
            "updated_at": 0.0}


def _reserve_request(now: float, group: str) -> tuple[bool, str, float]:
    month = _month_key(now)
    state, state_error = _read_usage(month)
    if state_error:
        return False, "usage ledger is unreadable", 0.0
    if state["provider_quota_exhausted_month"] == month:
        return False, "provider monthly quota reached", 0.0
    if state["requests_this_month"] >= SIFTINGIO_MONTHLY_REQUEST_LIMIT:
        return False, "monthly safety limit reached", 0.0
    wait = SIFTINGIO_MIN_REQUEST_INTERVAL - (
        now - state["last_request_at"]
    )
    if wait > 0:
        return False, "provider request pacing", wait

    state["requests_this_month"] += 1
    state["last_request_at"] = now
    state["requests_by_group"][group] = (
        state["requests_by_group"].get(group, 0) + 1
    )
    if not _write_usage(state):
        return False, "usage ledger cannot be saved", 0.0
    return True, "", 0.0


def _mark_provider_quota_exhausted(month: str) -> None:
    state, error = _read_usage(month)
    if error:
        logger.error("Could not read SiftingIO usage state; failing closed.")
        return
    state["provider_quota_exhausted_month"] = month
    if not _write_usage(state):
        logger.error("Could not persist SiftingIO quota status; failing closed.")


def _parse_as_of(value) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _bar_end_timestamp(timestamp: float, group: str) -> float:
    if group == "month":
        opened = datetime.fromtimestamp(timestamp, timezone.utc)
        if opened.month == 12:
            next_month = datetime(opened.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            next_month = datetime(
                opened.year, opened.month + 1, 1, tzinfo=timezone.utc
            )
        return next_month.timestamp()
    return timestamp + SIFTINGIO_GROUPS[group]["bar_seconds"]


def _parse_payload(
    payload, group: str, *, fetched_at: float
) -> tuple[Optional[SiftingCandleSet], str]:
    config = SIFTINGIO_GROUPS.get(group)
    if not config or not isinstance(payload, dict):
        return None, "invalid provider response"
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return None, "provider metadata is missing"
    symbol = "".join(
        str(meta.get("symbol") or "").replace("/", "").replace(" ", "").upper()
    )
    if symbol != SIFTINGIO_SYMBOL:
        return None, "provider returned the wrong symbol"
    if str(meta.get("interval") or "").lower() != config["interval"]:
        return None, "provider returned the wrong interval"
    as_of = _parse_as_of(meta.get("as_of"))
    if as_of is None or as_of > fetched_at + 5:
        return None, "provider timestamp is missing or invalid"
    if fetched_at - as_of > SIFTINGIO_MAX_METADATA_AGE_SECONDS:
        return None, "provider metadata is stale"
    rows = payload.get("data")
    if not isinstance(rows, list):
        return None, str(payload.get("message") or "provider bars are missing")

    parsed_rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            timestamp = float(row["t"])
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            opening, high, low, close = (
                float(row[key]) for key in ("o", "h", "l", "c")
            )
            volume = float(row.get("v") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        values = (timestamp, opening, high, low, close, volume)
        if not all(math.isfinite(value) for value in values):
            continue
        if (
            timestamp > fetched_at + 5
            or min(opening, high, low, close) <= 0
            or volume < 0
            or high < max(opening, close)
            or low > min(opening, close)
            or high < low
        ):
            continue
        # Only completed bars are eligible for caching or signal analysis.
        if _bar_end_timestamp(timestamp, group) > fetched_at:
            continue
        parsed_rows.append(
            (timestamp, opening, high, low, close, max(volume, 0.0))
        )

    parsed_rows.sort(key=lambda row: row[0])
    if not parsed_rows:
        return None, "no completed, valid candles were returned"
    if any(right[0] <= left[0]
           for left, right in zip(parsed_rows, parsed_rows[1:])):
        return None, "provider returned duplicate or unordered timestamps"
    latest_end = _bar_end_timestamp(parsed_rows[-1][0], group)
    if fetched_at - latest_end > config["max_age_seconds"]:
        age = fetched_at - latest_end
        return None, f"latest completed candles are stale by {age:.0f}s"
    if len(parsed_rows) < 30:
        return None, f"only {len(parsed_rows)} completed candles were returned"

    timestamps, opens, highs, lows, closes, volumes = map(list, zip(*parsed_rows))
    data = SiftingCandleSet(
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        volumes=volumes,
        timestamps=timestamps,
        fetched_at=fetched_at,
        as_of=as_of,
        interval=config["interval"],
    )
    return data, ""


def _cache_is_fresh(group: str, data: Optional[SiftingCandleSet], now: float) -> bool:
    if data is None or not data.timestamps:
        return False
    newest_end = _bar_end_timestamp(data.timestamps[-1], group)
    return now - newest_end <= SIFTINGIO_GROUPS[group]["max_age_seconds"]


async def _request_group(group: str, api_key: str) -> tuple[Optional[dict], int]:
    config = SIFTINGIO_GROUPS[group]
    start = (
        datetime.now(timezone.utc) - timedelta(days=config["history_days"])
    ).isoformat()
    params = {
        "start": start,
        "interval": config["interval"],
        "order": "desc",
        "limit": str(SIFTINGIO_MAX_REQUEST_ROWS),
    }
    headers = {
        "X-API-Key": api_key,
        "Accept-Encoding": "gzip",
        "Accept": "application/json",
    }
    async with aiohttp.ClientSession() as session:
        async with session.get(
            SIFTINGIO_BARS_URL,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            if response.status != 200:
                try:
                    body = await response.json(content_type=None)
                except Exception:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                body["_http_status"] = response.status
                body["_retry_after"] = response.headers.get("Retry-After")
                return body, response.status
            try:
                body = await response.json(content_type=None)
            except Exception:
                return None, response.status
            return (body if isinstance(body, dict) else None), response.status


async def fetch_group(group: str) -> Optional[SiftingCandleSet]:
    if group not in SIFTINGIO_GROUPS:
        logger.warning("No SiftingIO mapping for candle group %s.", group)
        _set_health("unavailable", group, "unknown candle group")
        return None

    config = SIFTINGIO_GROUPS[group]
    now = time.time()
    cached = _cache.get(group)
    if cached and now - cached.fetched_at < config["refresh_seconds"]:
        if _cache_is_fresh(group, cached, now):
            return cached
        _set_health("unavailable", group, "cached completed candles are stale")
        return None
    if now < _retry_at.get(group, 0.0):
        return cached if _cache_is_fresh(group, cached, now) else None

    async with _request_lock:
        now = time.time()
        cached = _cache.get(group)
        if cached and now - cached.fetched_at < config["refresh_seconds"]:
            if _cache_is_fresh(group, cached, now):
                return cached
            _set_health("unavailable", group, "cached completed candles are stale")
            return None
        if now < _retry_at.get(group, 0.0):
            return cached if _cache_is_fresh(group, cached, now) else None

        api_key = os.environ.get("SIFTINGIO_API_KEY", "").strip()
        if not api_key:
            _set_health("unavailable", group, "API key is not configured")
            _retry_at[group] = now + 60
            logger.warning("SiftingIO API key is unavailable; fetch skipped.")
            return None

        reserved, reason, wait = _reserve_request(now, group)
        if not reserved:
            if reason in {
                "monthly safety limit reached",
                "provider monthly quota reached",
                "usage ledger is unreadable",
                "usage ledger cannot be saved",
            }:
                _set_health("quota_exhausted", group, reason)
            elif reason == "provider request pacing":
                _retry_at[group] = now + max(1.0, wait)
                _set_health("temporarily_unavailable", group, reason)
            else:
                _set_health("unavailable", group, reason)
            logger.warning("SiftingIO request blocked: %s.", reason)
            return cached if _cache_is_fresh(group, cached, now) else None

        try:
            payload, status = await _request_group(group, api_key)
        except Exception as error:
            _set_health("temporarily_unavailable", group, "provider request failed")
            _failure_count[group] = _failure_count.get(group, 0) + 1
            delay = min(300, 30 * (2 ** min(_failure_count[group] - 1, 4)))
            _retry_at[group] = time.time() + delay
            logger.warning(
                "SiftingIO request failed for %s (%s).",
                group,
                type(error).__name__,
            )
            return cached if _cache_is_fresh(group, cached, time.time()) else None

        if status != 200 or payload is None:
            error_text = " ".join(str(payload.get(key, "")) for key in ("code", "message")).lower() \
                if isinstance(payload, dict) else ""
            if status == 429 and any(
                marker in error_text
                for marker in ("monthly", "quota", "credit exhausted")
            ):
                month = _month_key(time.time())
                _mark_provider_quota_exhausted(month)
                _set_health("quota_exhausted", group, "provider monthly quota reached")
                _retry_at[group] = _next_month_timestamp(time.time())
            else:
                _set_health(
                    "temporarily_unavailable",
                    group,
                    f"provider HTTP {status}" if status else "invalid provider response",
                )
                _failure_count[group] = _failure_count.get(group, 0) + 1
                retry_after = (
                    payload.get("_retry_after") if isinstance(payload, dict) else None
                )
                try:
                    delay = max(60, int(retry_after or 0)) if status == 429 else 30
                except (TypeError, ValueError):
                    delay = 60
                _retry_at[group] = time.time() + min(300, delay)
            logger.warning("SiftingIO returned HTTP %s for %s candles.", status, group)
            return cached if _cache_is_fresh(group, cached, time.time()) else None

        fetched_at = time.time()
        data, parse_error = _parse_payload(payload, group, fetched_at=fetched_at)
        if data is None:
            _set_health("unavailable", group, parse_error)
            _failure_count[group] = _failure_count.get(group, 0) + 1
            delay = min(
                300,
                max(
                    SIFTINGIO_MIN_REQUEST_INTERVAL,
                    30 * (2 ** min(_failure_count[group] - 1, 4)),
                ),
            )
            _retry_at[group] = time.time() + delay
            logger.warning(
                "SiftingIO %s candle data rejected: %s.",
                group,
                parse_error,
            )
            return cached if _cache_is_fresh(group, cached, time.time()) else None

        _cache[group] = data
        _retry_at.pop(group, None)
        _failure_count.pop(group, None)
        latest_open = data.timestamps[-1]
        logger.info(
            "SiftingIO returned %d completed XAUUSD %s candles; latest bar opened "
            "%s (open age %.0fs; metadata age %.0fs).",
            len(data),
            config["interval"],
            datetime.fromtimestamp(latest_open, timezone.utc).isoformat(),
            max(0.0, fetched_at - latest_open),
            max(0.0, fetched_at - data.as_of),
        )
        _set_health("available", group)
        return data


def reset_state_for_tests() -> None:
    _cache.clear()
    _retry_at.clear()
    _failure_count.clear()
    _health_by_group.clear()
