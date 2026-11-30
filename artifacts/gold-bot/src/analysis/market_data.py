import asyncio
import json
import logging
import math
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, List, Tuple

import aiohttp

logger = logging.getLogger(__name__)

YF_CHART   = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
GOLDAPI    = "https://api.gold-api.com/price/XAU"
SWISSQUOTE = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0",
    "Accept":     "application/json, text/plain, */*",
}

# Yahoo intervals/ranges are retained only for historical replay.
TF_PARAMS: Dict[str, Dict] = {
    "M1":  {"interval": "1m",  "range": "7d"},
    # Historical M3 replay is built from 1-minute Yahoo candles.
    "M3":  {"interval": "1m",  "range": "7d", "aggregate": 3},
    "M5":  {"interval": "5m",  "range": "2d"},
    "M15": {"interval": "15m", "range": "5d"},
    "M30": {"interval": "30m", "range": "10d"},
    "H1":  {"interval": "1h",  "range": "5d"},
    "H4":  {"interval": "1h",  "range": "60d"},
    "D1":  {"interval": "1d",  "range": "6mo"},
    "W1":  {"interval": "1wk", "range": "5y"},
    "MN1": {"interval": "1mo", "range": "10y"},
}

# Live signal candles come directly from Twelve Data's XAU/USD spot series.
# One shared intraday 1-minute request feeds all Scalp/Intraday intervals;
# slower groups keep the Basic plan's daily request budget available for
# higher-timeframe modes. Yahoo remains isolated to historical replay below.
TWELVE_DATA_URL = "https://api.twelvedata.com/time_series"
TWELVE_DATA_CANDLE_SOURCE = "twelve_data_spot"
VERIFIED_SPOT_CANDLE_SOURCES = frozenset({
    "spot_normalized_futures",  # historical/test compatibility only
    TWELVE_DATA_CANDLE_SOURCE,
})
TWELVE_DATA_GROUPS: Dict[str, Dict] = {
    "minute": {
        "interval": "1min",
        "outputsize": 5000,
        "refresh_seconds": 128,
        "bar_seconds": 60,
    },
    "hour": {
        "interval": "1h",
        "outputsize": 1500,
        "refresh_seconds": 18 * 60,
        "bar_seconds": 60 * 60,
    },
    "day": {
        "interval": "1day",
        "outputsize": 365,
        "refresh_seconds": 60 * 60,
        "bar_seconds": 24 * 60 * 60,
    },
    "week": {
        "interval": "1week",
        "outputsize": 260,
        "refresh_seconds": 24 * 60 * 60,
        "bar_seconds": 7 * 24 * 60 * 60,
    },
    "month": {
        "interval": "1month",
        "outputsize": 120,
        "refresh_seconds": 24 * 60 * 60,
        "bar_seconds": 31 * 24 * 60 * 60,
    },
}
TWELVE_DATA_TF_PARAMS: Dict[str, Dict] = {
    "M1":  {"group": "minute", "step": 1},
    "M3":  {"group": "minute", "step": 3},
    "M5":  {"group": "minute", "step": 5},
    "M15": {"group": "minute", "step": 15},
    "M30": {"group": "minute", "step": 30},
    "H1":  {"group": "minute", "step": 60},
    "H4":  {"group": "hour", "step": 4},
    "D1":  {"group": "day", "step": 1},
    "W1":  {"group": "week", "step": 1},
    "MN1": {"group": "month", "step": 1},
}
TWELVE_DATA_CREDIT_COST_PER_SYMBOL = 1
TWELVE_DATA_DAILY_REQUEST_LIMIT = 760  # reserve 40 credits below Basic's 800/day
TWELVE_DATA_MIN_REQUEST_INTERVAL = 12  # at most five requests/minute
TWELVE_DATA_MAX_CANDLE_AGE_SECONDS = 210  # measured provider lag + cache cycle + scan tick
TWELVE_DATA_MAX_SPOT_GAP = 8.0  # reject a candle feed materially off Swissquote
TWELVE_DATA_USAGE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "twelve_data_usage.json")
)

# Longer, real-candle windows for strategy replay. These ranges are deliberately
# separate from the short windows used for responsive live analysis.
BACKTEST_HISTORY_RANGES: Dict[str, str] = {
    "M1": "7d",
    "M3": "7d",
    "M5": "60d",
    "M15": "60d",
    "M30": "60d",
    "H1": "2y",
    "H4": "2y",
    "D1": "10y",
    "W1": "10y",
    "MN1": "10y",
}

MIN_CANDLES = 30

# ─── TTL Cache ────────────────────────────────────────────────────────────────
OHLCV_TTL  = 5 * 60   # 5 minutes
# Fast alert and manual-refresh timeframes need fresher candle context than
# long-horizon reports.  The live quote is refreshed separately, so keeping
# these short TTLs does not make a button tap wait for a provider request when
# the candle history is still recent.
OHLCV_TTL_BY_TIMEFRAME: Dict[str, int] = {
    "M1": 5,
    "M3": 5,
    "M5": 5,
    "M15": 5,
    "M30": 15,
    "H1": 15,
    "H4": 60,
    "D1": 60,
    "W1": 60,
    "MN1": 300,
}
# Exit monitoring uses this quote cache.  A long TTL can leave a fast SL/TP
# move invisible while the heavier analysis scan is still running.
PRICE_TTL  = 5        # seconds
MAX_SOURCE_SPREAD = 75.0
MAX_FUTURES_SPOT_DEVIATION = 100.0

_ohlcv_cache: Dict[str, Tuple["OHLCVData", float]] = {}
_twelve_data_cache: Dict[str, "OHLCVData"] = {}
_twelve_data_request_lock = asyncio.Lock()
_twelve_data_retry_at: Dict[str, float] = {}
_twelve_data_failure_count: Dict[str, int] = {}
_twelve_data_health = {
    "status": "unknown",
    "reason": "",
    "group": None,
    "updated_at": 0.0,
    "utc_date": "",
}
_price_cache: Tuple[float, float] = (0.0, 0.0)   # (price, timestamp)
_price_bbo_cache: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # bid, ask, timestamp
_price_source_cache = "unavailable"
_cache_lock = asyncio.Lock()


class OHLCVData:
    def __init__(self, opens, highs, lows, closes, volumes, spot_price: float = 0.0,
                 is_simulated: bool = False, timestamps: list = None,
                 fetched_at: float = 0.0, price_source: str = "unknown",
                 candle_source: str = "unknown", symbol: str = "unknown"):
        self.opens        = opens
        self.highs        = highs
        self.lows         = lows
        self.closes       = closes
        self.volumes      = volumes
        self.price        = spot_price if spot_price > 0 else (closes[-1] if closes else 0.0)
        self.is_simulated = is_simulated  # True when real data fetch failed — signals unreliable
        self.timestamps   = timestamps or []  # Unix timestamps per candle (open time)
        self.price_source = price_source
        self.candle_source = candle_source
        self.symbol = symbol
        # Exit detection uses this to reject an old cached object after a
        # market-data outage instead of treating its last wick as live evidence.
        self.fetched_at   = float(fetched_at or time.time())

    def __len__(self):
        return len(self.closes)


def is_verified_spot_candle_source(source: str) -> bool:
    """Whether candles are valid XAU/USD spot data for live signal paths."""
    return str(source or "") in VERIFIED_SPOT_CANDLE_SOURCES


def _clean(series: list) -> list:
    return [x for x in series if x is not None and x > 0]


def _aligned_ohlcv_rows(quote: dict, raw_timestamps: list) -> tuple:
    """Clean OHLCV rows without breaking candle-column alignment.

    Yahoo can return an occasional null inside one quote column. Cleaning each
    column independently shifts later values against the wrong timestamp and
    creates synthetic candles. Invalid price rows are discarded as a unit;
    missing/zero volume is safe and becomes zero.
    """
    price_keys = ("open", "high", "low", "close")
    price_columns = [quote.get(key, []) for key in price_keys]
    if not all(price_columns):
        return [], [], [], [], [], []

    row_count = min(len(column) for column in price_columns)
    raw_volumes = quote.get("volume", [])
    rows = []
    valid_indices = []
    for i in range(row_count):
        try:
            prices = tuple(float(column[i]) for column in price_columns)
        except (TypeError, ValueError):
            continue
        if any(price <= 0 for price in prices):
            continue
        try:
            volume = float(raw_volumes[i]) if i < len(raw_volumes) and raw_volumes[i] else 0.0
        except (TypeError, ValueError):
            volume = 0.0
        rows.append((*prices, max(volume, 0.0)))
        valid_indices.append(i)

    opens = [row[0] for row in rows]
    highs = [row[1] for row in rows]
    lows = [row[2] for row in rows]
    closes = [row[3] for row in rows]
    volumes = [row[4] for row in rows]

    # Timestamps must stay aligned with the filtered rows. If Yahoo's
    # timestamps are incomplete, omit them rather than guessing.
    timestamps = []
    if len(raw_timestamps) >= row_count:
        try:
            timestamps = [float(raw_timestamps[i]) for i in valid_indices]
        except (TypeError, ValueError):
            timestamps = []
        if len(timestamps) != len(rows):
            timestamps = []

    return opens, highs, lows, closes, volumes, timestamps


def _aggregate_bars(
    data: "OHLCVData",
    step: int,
    *,
    base_bar_seconds: int = None,
) -> "OHLCVData":
    """Aggregate only complete, contiguous provider bars on UTC boundaries."""
    if base_bar_seconds is None:
        base_bar_seconds = 3600 if step == 4 else 60
    n    = len(data.closes)
    opens, highs, lows, closes, volumes, timestamps = [], [], [], [], [], []
    if data.timestamps and len(data.timestamps) == n:
        bucket_seconds = step * base_bar_seconds
        groups = []
        current_key = None
        for i, timestamp in enumerate(data.timestamps):
            seconds = int(float(timestamp))
            key = seconds - seconds % bucket_seconds
            if key != current_key:
                groups.append([])
                current_key = key
            groups[-1].append(i)
        for indices in groups:
            if (
                len(indices) != step
                or any(
                    float(data.timestamps[right])
                    - float(data.timestamps[left]) != base_bar_seconds
                    for left, right in zip(indices, indices[1:])
                )
            ):
                continue
            first, last = indices[0], indices[-1]
            opens.append(data.opens[first])
            highs.append(max(data.highs[i] for i in indices))
            lows.append(min(data.lows[i] for i in indices))
            closes.append(data.closes[last])
            volumes.append(sum(data.volumes[i] for i in indices if data.volumes[i]))
            timestamps.append(float(data.timestamps[first]))
    else:
        for i in range(0, n - step + 1, step):
            opens.append(data.opens[i])
            highs.append(max(data.highs[i:i + step]))
            lows.append(min(data.lows[i:i + step]))
            closes.append(data.closes[i + step - 1])
            volumes.append(sum(v for v in data.volumes[i:i + step] if v))
    result              = OHLCVData(opens, highs, lows, closes, volumes,
                                    is_simulated=data.is_simulated,
                                    timestamps=timestamps,
                                    fetched_at=data.fetched_at,
                                    price_source=data.price_source,
                                    candle_source=data.candle_source,
                                    symbol=data.symbol)
    result.price        = data.price
    return result


# ─── Spot price sources ───────────────────────────────────────────────────────

async def _fetch_goldapi(session: aiohttp.ClientSession) -> Optional[float]:
    try:
        async with session.get(GOLDAPI, headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=6)) as r:
            if r.status == 200:
                d     = await r.json(content_type=None)
                price = d.get("price")
                if price and 500 < float(price) < 25000:
                    return float(price)
    except Exception as e:
        logger.warning(f"gold-api.com fetch failed: {e}")
    return None


async def _fetch_swissquote(session: aiohttp.ClientSession) -> Optional[float]:
    global _price_bbo_cache
    try:
        async with session.get(SWISSQUOTE, headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=6)) as r:
            if r.status == 200:
                d = await r.json(content_type=None)
                if isinstance(d, list) and d:
                    profiles = d[0].get("spreadProfilePrices", [])
                    if profiles:
                        bid = profiles[0].get("bid", 0)
                        ask = profiles[0].get("ask", 0)
                        bid = float(bid)
                        ask = float(ask)
                        mid = (bid + ask) / 2
                        if 500 < bid <= ask < 25000:
                            _price_bbo_cache = (bid, ask, time.time())
                            return mid
    except Exception as e:
        logger.warning(f"swissquote fetch failed: {e}")
    return None


def _first_valid_spot(
    results: list, reference: float = 0.0
) -> Optional[float]:
    """Return a mutually consistent spot quote from concurrent sources.

    A single source can return a syntactically valid but stale quote. When
    multiple sources disagree materially, do not silently choose the first
    result; callers can use their fallback feed instead.
    """
    values = []
    for result in results:
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            value = float(result)
            if 500 < value < 25000:
                values.append(value)
    if not values:
        return None

    if len(values) > 1 and max(values) - min(values) > MAX_SOURCE_SPREAD:
        if reference and reference > 0:
            nearest = min(values, key=lambda value: abs(value - reference))
            if abs(nearest - reference) <= MAX_SOURCE_SPREAD:
                return nearest
        return None

    if reference and reference > 0:
        value = values[0]
        if abs(value - reference) > MAX_FUTURES_SPOT_DEVIATION:
            return None
    return values[0]


def _select_swissquote_spot(
    swissquote_result,
    reference: float = 0.0,
) -> tuple[Optional[float], str]:
    """Select Swissquote as the sole executable XAU/USD spot source."""
    swissquote = (
        float(swissquote_result)
        if isinstance(swissquote_result, (int, float))
        and not isinstance(swissquote_result, bool)
        and 500 < float(swissquote_result) < 25000
        else None
    )
    if swissquote is None:
        return None, "Swissquote spot quote unavailable"
    if reference > 0 and abs(swissquote - reference) > MAX_FUTURES_SPOT_DEVIATION:
        return None, "Swissquote spot quote is inconsistent with the recent reference"
    return swissquote, ""


async def _fetch_yf_last_close(session: aiohttp.ClientSession) -> Optional[float]:
    try:
        url = f"{YF_CHART}?interval=1m&range=1d"
        async with session.get(url, headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status == 200:
                d     = await r.json(content_type=None)
                price = d["chart"]["result"][0]["meta"]["regularMarketPrice"]
                if price and 500 < float(price) < 25000:
                    logger.info(f"Fallback: YF futures {price:.2f} (includes basis)")
                    return float(price)
    except Exception as e:
        logger.warning(f"YF futures fetch failed: {e}")
    return None


async def get_gold_price(force_refresh: bool = False) -> float:
    """Return XAU/USD spot, optionally bypassing the short-lived quote cache."""
    global _price_cache, _price_bbo_cache, _price_source_cache
    async with _cache_lock:
        cached_price, cached_ts = _price_cache
        if (
            not force_refresh
            and cached_price > 0
            and (time.time() - cached_ts) < PRICE_TTL
        ):
            return cached_price

    # Do not reuse an old executable quote when the matching spot snapshot is
    # being refreshed.
    _price_bbo_cache = (0.0, 0.0, 0.0)
    async with aiohttp.ClientSession() as session:
        # Swissquote is the user's broker-matching executable spot reference.
        # Do not wait for or substitute another provider or GC=F for spot.
        swissquote_result = await _fetch_swissquote(session)
        selected, rejection = _select_swissquote_spot(
            swissquote_result,
            reference=cached_price if cached_price > 0 else 0.0,
        )
        if selected is not None:
            async with _cache_lock:
                _price_cache = (selected, time.time())
                _price_source_cache = "spot"
            logger.info(f"Swissquote spot price: {selected:.2f}")
            return selected

    async with _cache_lock:
        _price_cache = (0.0, 0.0)
        _price_bbo_cache = (0.0, 0.0, 0.0)
        _price_source_cache = "unavailable"
    logger.warning("Spot price unavailable; failing closed: %s", rejection)
    return 0.0


def get_cached_gold_quote(mid_price: float) -> dict:
    """Pair a validated price snapshot with source identity and fresh bid/ask.

    Swissquote is the executable XAU/USD quote. The historical Yahoo futures
    proxy must never be used to open or close an XAU/USD position.
    """
    try:
        mid_price = float(mid_price)
    except (TypeError, ValueError):
        mid_price = 0.0
    bid, ask, captured_at = _price_bbo_cache
    source = _price_source_cache
    symbol = "XAU/USD" if source == "spot" else "GC=F" if source == "yf_futures" else "UNKNOWN"
    quote_is_fresh = (
        source == "spot"
        and
        mid_price > 0
        and captured_at > 0
        and time.time() - captured_at <= PRICE_TTL + 2
        and 0 < bid <= ask
        and ask - bid <= MAX_SOURCE_SPREAD
        and abs((bid + ask) / 2 - mid_price) <= MAX_SOURCE_SPREAD
    )
    return {
        "symbol": symbol,
        "source": source,
        "mid": mid_price,
        "bid": bid if quote_is_fresh else None,
        "ask": ask if quote_is_fresh else None,
        "spread_available": bool(quote_is_fresh),
    }


def _parse_twelve_data_timestamp(value) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _parse_twelve_data_payload(
    payload: dict,
    group: str,
    *,
    fetched_at: float = None,
) -> Optional["OHLCVData"]:
    """Validate and normalize Twelve Data's descending XAU/USD response."""
    config = TWELVE_DATA_GROUPS.get(group)
    if not config or not isinstance(payload, dict) or payload.get("status") != "ok":
        return None

    meta = payload.get("meta") or {}
    symbol = str(meta.get("symbol") or "").replace(" ", "").upper()
    interval = str(meta.get("interval") or "").lower()
    if symbol != "XAU/USD" or interval != config["interval"].lower():
        return None

    values = payload.get("values")
    if not isinstance(values, list):
        return None

    current_time = float(fetched_at if fetched_at is not None else time.time())
    parsed_rows = []
    for row in values:
        if not isinstance(row, dict):
            continue
        timestamp = _parse_twelve_data_timestamp(row.get("datetime"))
        if timestamp is None or timestamp > current_time + 5:
            continue
        try:
            opening, high, low, close = (
                float(row[name]) for name in ("open", "high", "low", "close")
            )
            volume = float(row.get("volume") or 0.0)
        except (TypeError, ValueError):
            continue
        if (
            not all(math.isfinite(value) for value in (opening, high, low, close, volume))
            or min(opening, high, low, close) <= 0
            or high < max(opening, close)
            or low > min(opening, close)
            or high < low
        ):
            continue
        parsed_rows.append(
            (timestamp, opening, high, low, close, max(volume, 0.0))
        )

    parsed_rows.sort(key=lambda row: row[0])
    if len(parsed_rows) < MIN_CANDLES:
        return None
    if any(
        right[0] <= left[0]
        for left, right in zip(parsed_rows, parsed_rows[1:])
    ):
        return None

    timestamps, opens, highs, lows, closes, volumes = map(
        list, zip(*parsed_rows)
    )
    return OHLCVData(
        opens,
        highs,
        lows,
        closes,
        volumes,
        spot_price=closes[-1],
        timestamps=timestamps,
        fetched_at=current_time,
        price_source="twelve_data",
        candle_source=TWELVE_DATA_CANDLE_SOURCE,
        symbol="XAU/USD",
    )


def twelve_data_request_groups(timeframes) -> tuple[str, ...]:
    """Return the unique provider groups needed to analyze these timeframes."""
    unknown = {str(timeframe) for timeframe in timeframes} - set(TWELVE_DATA_TF_PARAMS)
    if unknown:
        raise ValueError(
            "No Twelve Data mapping for timeframe(s): "
            + ", ".join(sorted(unknown))
        )
    return tuple(sorted({
        TWELVE_DATA_TF_PARAMS[str(timeframe)]["group"]
        for timeframe in timeframes
    }))


def estimate_twelve_data_credits(
    timeframes, cached_groups=(), cached_timeframes=()
) -> int:
    """Estimate credits after both timeframe and shared-group cache hits."""
    timeframes = tuple(str(timeframe) for timeframe in timeframes)
    twelve_data_request_groups(timeframes)
    cached_timeframes = {str(timeframe) for timeframe in cached_timeframes}
    needed_groups = {
        TWELVE_DATA_TF_PARAMS[timeframe]["group"]
        for timeframe in timeframes
        if timeframe not in cached_timeframes
    }
    return (
        len(needed_groups - {str(group) for group in cached_groups})
        * TWELVE_DATA_CREDIT_COST_PER_SYMBOL
    )


def get_twelve_data_usage_snapshot(now: float = None) -> dict:
    """Read today's conservative request/credit count without exposing secrets."""
    current_time = float(now if now is not None else time.time())
    day = datetime.fromtimestamp(
        current_time, tz=timezone.utc
    ).date().isoformat()
    try:
        with open(TWELVE_DATA_USAGE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
        if not isinstance(state, dict):
            raise ValueError("usage state is invalid")
    except FileNotFoundError:
        state = {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {
            "utc_date": day,
            "requests_today": TWELVE_DATA_DAILY_REQUEST_LIMIT,
            "requests_by_group": {},
            "daily_limit": TWELVE_DATA_DAILY_REQUEST_LIMIT,
            "remaining": 0,
            "limit_reached": True,
            "state_error": True,
        }

    if state.get("utc_date") != day:
        requests_today = 0
        requests_by_group = {}
    else:
        try:
            requests_today = max(0, int(state.get("requests_today", 0)))
            raw_by_group = state.get("requests_by_group", {})
            requests_by_group = (
                {
                    str(group): max(0, int(count))
                    for group, count in raw_by_group.items()
                }
                if isinstance(raw_by_group, dict)
                else {}
            )
        except (TypeError, ValueError):
            return {
                "utc_date": day,
                "requests_today": TWELVE_DATA_DAILY_REQUEST_LIMIT,
                "requests_by_group": {},
                "daily_limit": TWELVE_DATA_DAILY_REQUEST_LIMIT,
                "remaining": 0,
                "limit_reached": True,
                "state_error": True,
            }
    return {
        "utc_date": day,
        "requests_today": requests_today,
        "requests_by_group": requests_by_group,
        "daily_limit": TWELVE_DATA_DAILY_REQUEST_LIMIT,
        "remaining": max(0, TWELVE_DATA_DAILY_REQUEST_LIMIT - requests_today),
        "limit_reached": requests_today >= TWELVE_DATA_DAILY_REQUEST_LIMIT,
        "provider_quota_exhausted": (
            state.get("provider_quota_exhausted_date") == day
        ),
        "state_error": False,
    }


def get_twelve_data_health_snapshot() -> dict:
    """Expose the most recent candle-feed health without attempting a request."""
    usage = get_twelve_data_usage_snapshot()
    today = usage["utc_date"]
    if usage["limit_reached"] or usage.get("provider_quota_exhausted"):
        return {
            **usage,
            "status": "quota_exhausted",
            "reason": (
                "usage ledger unreadable"
                if usage.get("state_error")
                else "provider reported exhausted credits"
                if usage.get("provider_quota_exhausted")
                else "daily request budget reached"
            ),
            "group": None,
            "updated_at": time.time(),
        }
    if _twelve_data_health.get("utc_date") != today:
        return {
            **usage,
            "status": "unknown",
            "reason": "",
            "group": None,
            "updated_at": 0.0,
        }
    return {**usage, **_twelve_data_health}


def _set_twelve_data_health(
    status: str, group: str | None = None, reason: str = ""
) -> None:
    _twelve_data_health.update({
        "status": str(status),
        "reason": str(reason),
        "group": group,
        "updated_at": time.time(),
        "utc_date": datetime.now(timezone.utc).date().isoformat(),
    })


def _mark_twelve_data_provider_quota_exhausted(day: str) -> None:
    """Persist a provider-reported daily quota failure across bot restarts."""
    try:
        with open(TWELVE_DATA_USAGE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
        if not isinstance(state, dict):
            state = {}
    except (OSError, json.JSONDecodeError):
        state = {}
    if state.get("utc_date") != day:
        state = {
            "utc_date": day,
            "requests_today": 0,
            "last_request_at": 0.0,
            "requests_by_group": {},
        }
    state["provider_quota_exhausted_date"] = day
    temporary_path = f"{TWELVE_DATA_USAGE_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(TWELVE_DATA_USAGE_PATH), exist_ok=True)
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)
        os.replace(temporary_path, TWELVE_DATA_USAGE_PATH)
    except OSError:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        logger.error("Could not persist Twelve Data quota status; failing closed.")


def _twelve_data_cache_is_fresh_enough(
    group: str, data: Optional["OHLCVData"], now: float
) -> bool:
    """Reuse an expired group cache only while its source bars remain usable."""
    if data is None or not data.timestamps:
        return False
    config = TWELVE_DATA_GROUPS[group]
    newest_bar_end = data.timestamps[-1] + config["bar_seconds"]
    maximum_age = (
        TWELVE_DATA_MAX_CANDLE_AGE_SECONDS
        if group == "minute"
        else 2 * config["bar_seconds"]
    )
    return now - newest_bar_end <= maximum_age


def _reserve_twelve_data_request(
    now: float = None, group: str = "unknown"
) -> tuple[bool, str]:
    """Persist a conservative one-credit-per-symbol budget before requesting."""
    current_time = float(now if now is not None else time.time())
    day = datetime.fromtimestamp(current_time, tz=timezone.utc).date().isoformat()
    try:
        with open(TWELVE_DATA_USAGE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
        if not isinstance(state, dict):
            return False, "usage state is invalid"
    except FileNotFoundError:
        state = {}
    except (OSError, json.JSONDecodeError):
        return False, "usage state cannot be read"

    if state.get("utc_date") != day:
        requests_today = 0
        last_request_at = 0.0
        requests_by_group = {}
    else:
        try:
            requests_today = max(0, int(state.get("requests_today", 0)))
            last_request_at = max(0.0, float(state.get("last_request_at", 0.0)))
            raw_by_group = state.get("requests_by_group", {})
            requests_by_group = (
                {
                    str(name): max(0, int(count))
                    for name, count in raw_by_group.items()
                }
                if isinstance(raw_by_group, dict)
                else {}
            )
        except (TypeError, ValueError):
            return False, "usage state is invalid"

    if state.get("utc_date") != day:
        requests_by_group = {}

    if (
        state.get("provider_quota_exhausted_date") == day
        or requests_today >= TWELVE_DATA_DAILY_REQUEST_LIMIT
    ):
        return False, "daily safety limit reached"
    if current_time - last_request_at < TWELVE_DATA_MIN_REQUEST_INTERVAL:
        return False, "provider request interval not reached"

    updated = {
        **state,
        "utc_date": day,
        "requests_today": requests_today + TWELVE_DATA_CREDIT_COST_PER_SYMBOL,
        "last_request_at": current_time,
        "requests_by_group": {
            **requests_by_group,
            str(group): requests_by_group.get(str(group), 0)
            + TWELVE_DATA_CREDIT_COST_PER_SYMBOL,
        },
    }
    temporary_path = f"{TWELVE_DATA_USAGE_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(TWELVE_DATA_USAGE_PATH), exist_ok=True)
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(updated, state_file)
        os.replace(temporary_path, TWELVE_DATA_USAGE_PATH)
    except OSError:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        return False, "usage state cannot be saved"
    return True, ""


async def _fetch_twelve_data_group(group: str) -> Optional["OHLCVData"]:
    """Fetch a quota-limited, shared XAU/USD series for one interval group."""
    config = TWELVE_DATA_GROUPS.get(group)
    if not config:
        return None

    now = time.time()
    cached = _twelve_data_cache.get(group)
    if cached and now - cached.fetched_at < config["refresh_seconds"]:
        return cached
    if now < _twelve_data_retry_at.get(group, 0.0):
        return cached if _twelve_data_cache_is_fresh_enough(group, cached, now) else None

    async with _twelve_data_request_lock:
        now = time.time()
        cached = _twelve_data_cache.get(group)
        if cached and now - cached.fetched_at < config["refresh_seconds"]:
            return cached
        if now < _twelve_data_retry_at.get(group, 0.0):
            return (
                cached
                if _twelve_data_cache_is_fresh_enough(group, cached, now)
                else None
            )

        api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
        if not api_key:
            logger.warning("Twelve Data API key is unavailable; candle fetch skipped.")
            _set_twelve_data_health(
                "unavailable", group, "API key is not configured"
            )
            _twelve_data_retry_at[group] = now + 60
            return None

        reserved, reason = _reserve_twelve_data_request(now, group=group)
        if not reserved:
            if reason == "daily safety limit reached":
                already_limited = (
                    _twelve_data_health.get("status") == "quota_exhausted"
                    and _twelve_data_health.get("utc_date")
                    == datetime.now(timezone.utc).date().isoformat()
                )
                _set_twelve_data_health(
                    "quota_exhausted", group, "bot daily request guard reached"
                )
                if not already_limited:
                    logger.warning(
                        "Twelve Data daily safety limit reached; reusing only fresh "
                        "cached candles and failing closed when they expire."
                    )
            elif reason == "provider request interval not reached":
                try:
                    with open(TWELVE_DATA_USAGE_PATH, "r", encoding="utf-8") as f:
                        last_request_at = float(json.load(f).get("last_request_at", 0))
                    _twelve_data_retry_at[group] = max(
                        now + 0.5,
                        last_request_at + TWELVE_DATA_MIN_REQUEST_INTERVAL,
                    )
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    _twelve_data_retry_at[group] = now + 5
                if _twelve_data_cache_is_fresh_enough(group, cached, now):
                    return cached
                _set_twelve_data_health(
                    "temporarily_unavailable", group, "local request pacing"
                )
            else:
                _set_twelve_data_health(
                    "quota_exhausted", group, "request budget state is unavailable"
                )
                logger.error("Twelve Data request blocked: %s.", reason)
            return (
                cached
                if _twelve_data_cache_is_fresh_enough(group, cached, now)
                else None
            )

        params = {
            "symbol": "XAU/USD",
            "interval": config["interval"],
            "outputsize": config["outputsize"],
            "timezone": "UTC",
            "apikey": api_key,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    TWELVE_DATA_URL,
                    params=params,
                    headers=HEADERS,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        try:
                            error_payload = await response.json(content_type=None)
                        except Exception:
                            error_payload = {}
                        error_message = (
                            str(error_payload.get("message", "")).lower()
                            if isinstance(error_payload, dict)
                            else ""
                        )
                        looks_like_quota = any(
                            marker in error_message
                            for marker in ("credit", "daily limit", "quota exhausted")
                        )
                        if looks_like_quota:
                            today = datetime.now(timezone.utc).date().isoformat()
                            _mark_twelve_data_provider_quota_exhausted(today)
                            _set_twelve_data_health(
                                "quota_exhausted",
                                group,
                                "provider reported exhausted credits",
                            )
                            tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
                            _twelve_data_retry_at[group] = datetime.combine(
                                tomorrow, datetime.min.time(), tzinfo=timezone.utc
                            ).timestamp()
                        else:
                            _set_twelve_data_health(
                                "temporarily_unavailable",
                                group,
                                f"provider HTTP {response.status}",
                            )
                            _twelve_data_failure_count[group] = (
                                _twelve_data_failure_count.get(group, 0) + 1
                            )
                            delay = min(
                                300,
                                30 * (2 ** min(
                                    _twelve_data_failure_count[group] - 1, 4
                                )),
                            )
                            if response.status == 429:
                                delay = max(delay, 60)
                            _twelve_data_retry_at[group] = time.time() + delay
                        logger.warning(
                            "Twelve Data returned HTTP %s for %s candles.",
                            response.status,
                            group,
                        )
                        return (
                            cached
                            if _twelve_data_cache_is_fresh_enough(
                                group, cached, time.time()
                            )
                            else None
                        )
                    payload = await response.json(content_type=None)
        except Exception as error:
            # Do not log the exception text: HTTP errors can include the API
            # URL, whose query string contains the secret key.
            logger.warning(
                "Twelve Data request failed for %s (%s).",
                group,
                type(error).__name__,
            )
            _set_twelve_data_health(
                "temporarily_unavailable", group, "provider request failed"
            )
            _twelve_data_failure_count[group] = (
                _twelve_data_failure_count.get(group, 0) + 1
            )
            delay = min(
                300,
                30 * (2 ** min(_twelve_data_failure_count[group] - 1, 4)),
            )
            _twelve_data_retry_at[group] = time.time() + delay
            return (
                cached
                if _twelve_data_cache_is_fresh_enough(group, cached, time.time())
                else None
            )

        try:
            data = _parse_twelve_data_payload(payload, group, fetched_at=time.time())
        except Exception as error:
            logger.warning(
                "Twelve Data payload parsing failed for %s (%s).",
                group,
                type(error).__name__,
            )
            data = None
        if data is None:
            error_code = payload.get("code") if isinstance(payload, dict) else None
            error_message = (
                str(payload.get("message", "")).lower()
                if isinstance(payload, dict)
                else ""
            )
            looks_like_quota = (
                any(
                    marker in error_message
                    for marker in ("credit", "daily limit", "quota exhausted")
                )
            )
            if looks_like_quota:
                today = datetime.now(timezone.utc).date().isoformat()
                _mark_twelve_data_provider_quota_exhausted(today)
                _set_twelve_data_health(
                    "quota_exhausted",
                    group,
                    "provider reported exhausted credits",
                )
                tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
                _twelve_data_retry_at[group] = datetime.combine(
                    tomorrow, datetime.min.time(), tzinfo=timezone.utc
                ).timestamp()
            else:
                _set_twelve_data_health(
                    "temporarily_unavailable", group, "invalid provider response"
                )
                _twelve_data_failure_count[group] = (
                    _twelve_data_failure_count.get(group, 0) + 1
                )
                delay = min(
                    300,
                    30 * (2 ** min(_twelve_data_failure_count[group] - 1, 4)),
                )
                _twelve_data_retry_at[group] = time.time() + delay
            logger.warning(
                "Twelve Data returned invalid XAU/USD %s candles (code=%s).",
                group,
                error_code,
            )
            return (
                cached
                if _twelve_data_cache_is_fresh_enough(group, cached, time.time())
                else None
            )

        _twelve_data_cache[group] = data
        _twelve_data_retry_at.pop(group, None)
        _twelve_data_failure_count.pop(group, None)
        latest_bar_open = data.timestamps[-1] if data.timestamps else None
        latest_bar_open_age = (
            max(0.0, time.time() - latest_bar_open)
            if latest_bar_open is not None
            else None
        )
        latest_bar_state = (
            "forming"
            if latest_bar_open is not None
            and latest_bar_open + config["bar_seconds"] > time.time()
            else "complete"
        )
        latest_bar_open_utc = (
            datetime.fromtimestamp(latest_bar_open, timezone.utc).isoformat()
            if latest_bar_open is not None
            else "unavailable"
        )
        logger.info(
            "Twelve Data returned %d XAU/USD %s candles; latest bar opened %s "
            "(%s; open age %.0fs).",
            len(data),
            group,
            latest_bar_open_utc,
            latest_bar_state,
            latest_bar_open_age if latest_bar_open_age is not None else -1.0,
        )
        return data


async def _fetch_ohlcv_raw(
    timeframe: str,
    *,
    data_range: str = None,
    include_live_spot: bool = True,
) -> Optional["OHLCVData"]:
    """Fetch live XAU/USD candles from Twelve Data, never Yahoo fallbacks."""
    if not include_live_spot:
        return await _fetch_yahoo_ohlcv_raw(
            timeframe,
            data_range=data_range,
            include_live_spot=False,
        )

    params = TWELVE_DATA_TF_PARAMS.get(timeframe)
    if not params:
        logger.warning("No Twelve Data candle mapping for %s.", timeframe)
        _set_twelve_data_health(
            "unavailable", None, f"no candle mapping for {timeframe}"
        )
        return None

    group = params["group"]
    base = await _fetch_twelve_data_group(group)
    if base is None:
        return None

    if group == "minute" and base.timestamps:
        newest_bar_end = base.timestamps[-1] + TWELVE_DATA_GROUPS[group]["bar_seconds"]
        source_age = time.time() - newest_bar_end
        if source_age > TWELVE_DATA_MAX_CANDLE_AGE_SECONDS:
            _set_twelve_data_health(
                "unavailable", group, f"candles stale by {source_age:.0f}s"
            )
            logger.warning(
                "[%s] Twelve Data candles are stale by %.0fs; failing closed.",
                timeframe,
                source_age,
            )
            return None

    step = int(params["step"])
    if step > 1:
        data = _aggregate_bars(
            base,
            step,
            base_bar_seconds=TWELVE_DATA_GROUPS[group]["bar_seconds"],
        )
    else:
        data = OHLCVData(
            list(base.opens),
            list(base.highs),
            list(base.lows),
            list(base.closes),
            list(base.volumes),
            spot_price=base.price,
            timestamps=list(base.timestamps),
            fetched_at=base.fetched_at,
            price_source=base.price_source,
            candle_source=base.candle_source,
            symbol=base.symbol,
        )

    if len(data) < MIN_CANDLES or len(data.timestamps) != len(data):
        _set_twelve_data_health(
            "unavailable", group, f"insufficient complete {timeframe} candles"
        )
        logger.warning(
            "Twelve Data has insufficient complete %s candles (%d).",
            timeframe,
            len(data),
        )
        return None

    spot = await get_gold_price()
    if spot <= 0:
        _set_twelve_data_health(
            "unavailable", group, "Swissquote quote unavailable"
        )
        logger.warning("[%s] Swissquote unavailable; Twelve Data candles withheld.", timeframe)
        return None

    if (
        group == "minute"
        and abs(float(base.closes[-1]) - spot) > TWELVE_DATA_MAX_SPOT_GAP
    ):
        _set_twelve_data_health(
            "unavailable", group, "Swissquote/candle price mismatch"
        )
        logger.warning(
            "[%s] Twelve Data and Swissquote differ by %.2f; candles withheld.",
            timeframe,
            abs(float(base.closes[-1]) - spot),
        )
        return None

    data.price = spot
    data.price_source = "spot"
    data.candle_source = TWELVE_DATA_CANDLE_SOURCE
    data.symbol = "XAU/USD"
    _set_twelve_data_health("available", group)
    return data


# ─── Historical OHLCV ─────────────────────────────────────────────────────────

async def _fetch_yahoo_ohlcv_raw(
    timeframe: str,
    *,
    data_range: str = None,
    include_live_spot: bool = True,
) -> Optional["OHLCVData"]:
    params       = TF_PARAMS.get(timeframe, TF_PARAMS["H1"])
    aggregate_h4 = timeframe == "H4"
    aggregate_m3 = timeframe == "M3"
    url          = (
        f"{YF_CHART}?interval={params['interval']}"
        f"&range={data_range or params['range']}"
    )

    try:
        async with aiohttp.ClientSession() as session:
            if include_live_spot:
                # Fetch Yahoo's candle proxy and Swissquote spot concurrently.
                ohlcv_resp, swissquote_result = await asyncio.gather(
                    session.get(
                        url,
                        headers=HEADERS,
                        timeout=aiohttp.ClientTimeout(total=12),
                    ),
                    _fetch_swissquote(session),
                    return_exceptions=True,
                )
            else:
                # Historical replay uses the provider's internally consistent
                # futures series and does not need a current spot quote.
                ohlcv_resp = await session.get(
                    url,
                    headers=HEADERS,
                    timeout=aiohttp.ClientTimeout(total=20),
                )
                swissquote_result = None
            if include_live_spot:
                spot_price, spot_rejection = _select_swissquote_spot(
                    swissquote_result,
                )
            else:
                spot_price, spot_rejection = None, ""
            if spot_rejection:
                logger.warning(
                    "[%s] Swissquote price unavailable or inconsistent: %s",
                    timeframe,
                    spot_rejection,
                )

            async with ohlcv_resp as resp:
                if resp.status != 200:
                    logger.warning(f"YF returned {resp.status} for {timeframe}")
                    return None
                raw = await resp.json(content_type=None)

        chart   = raw.get("chart", {})
        results = chart.get("result") or []
        if not results:
            err = (chart.get("error") or {})
            logger.warning(
                f"YF returned no result for {timeframe}: "
                f"{err.get('description', 'unknown error')}"
            )
            return None
        result = results[0]
        quote  = result["indicators"]["quote"][0]
        opens, highs, lows, closes, volumes, timestamps = _aligned_ohlcv_rows(
            quote, result.get("timestamp", [])
        )

        min_len = min(len(opens), len(highs), len(lows), len(closes))
        if min_len < MIN_CANDLES:
            logger.warning(f"Not enough candles for {timeframe}: {min_len}")
            return None

        opens   = opens[:min_len]
        highs   = highs[:min_len]
        lows    = lows[:min_len]
        closes  = closes[:min_len]
        volumes = volumes[:min_len] if volumes else [0] * min_len
        timestamps = timestamps[:min_len]
        futures_last = closes[-1]

        # A spot source that is far outside the normal futures basis is stale
        # or malformed. Do not let it make analysis internally inconsistent or
        # feed an impossible live price into trade tracking.
        if (
            spot_price
            and abs(futures_last - spot_price) > MAX_FUTURES_SPOT_DEVIATION
        ):
            logger.warning(
                "Ignoring inconsistent spot quote %.2f vs futures %.2f.",
                spot_price,
                futures_last,
            )
            spot_price = None

        # Normalize Yahoo futures OHLCV to the Swissquote spot price by
        # subtracting the signed basis.
        basis = futures_last - spot_price if spot_price and spot_price > 0 else None
        candle_source = "yf_futures"
        if basis is not None and abs(basis) < 60:
            basis = futures_last - spot_price
            opens   = [round(o - basis, 2) for o in opens]
            highs   = [round(h - basis, 2) for h in highs]
            lows    = [round(l - basis, 2) for l in lows]
            closes  = [round(c - basis, 2) for c in closes]
            candle_source = "spot_normalized_futures"
            logger.info(
                f"[{timeframe}] Basis-adjusted {basis:+.2f} "
                f"(futures {futures_last:.2f} → spot {spot_price:.2f})"
            )
            effective_spot = spot_price
        else:
            effective_spot = spot_price if (spot_price and spot_price > 0) else futures_last

        data = OHLCVData(
            opens,
            highs,
            lows,
            closes,
            volumes,
            effective_spot,
            timestamps=timestamps,
            fetched_at=time.time(),
            price_source="spot" if spot_price and spot_price > 0 else "yf_futures",
            candle_source=candle_source,
            symbol="GC=F",
        )

        if aggregate_h4:
            data = _aggregate_bars(data, 4)
        elif aggregate_m3:
            data = _aggregate_bars(data, 3)
            if len(data) < 10:
                logger.warning(f"Not enough {timeframe} candles after aggregation")
                return None

        logger.info(
            f"Fetched {len(data)} {timeframe} candles | "
            f"Spot: {data.price:.2f}  Basis: {futures_last - effective_spot:+.2f}"
        )
        return data

    except Exception as e:
        logger.error(f"OHLCV fetch failed [{timeframe}]: {e}")
        return None


async def fetch_ohlcv(timeframe: str) -> Optional["OHLCVData"]:
    """Fetch live XAU/USD candles with a timeframe-aware cache."""
    cached_data = None
    cache_ttl = OHLCV_TTL_BY_TIMEFRAME.get(timeframe, OHLCV_TTL)
    async with _cache_lock:
        if timeframe in _ohlcv_cache:
            cached_data, cached_ts = _ohlcv_cache[timeframe]
            if (time.time() - cached_ts) < cache_ttl:
                logger.debug(f"OHLCV cache hit [{timeframe}]")
            else:
                cached_data = None

    if cached_data is not None:
        # Candle history can remain cached, but the live spot snapshot must not
        # become the entry price for several minutes. Fetch outside the cache
        # lock because get_gold_price uses the same lock internally.
        spot = await get_gold_price()
        if spot > 0:
            cached_data.price = spot
            cached_data.price_source = _price_source_cache
        return cached_data

    data = await _fetch_ohlcv_raw(timeframe)

    if data is None:
        logger.warning(
            "Verified live candles unavailable for %s — using non-actionable "
            "simulation fallback.",
            timeframe,
        )
        data = _simulate_ohlcv(timeframe)

    if data is not None:
        async with _cache_lock:
            _ohlcv_cache[timeframe] = (data, time.time())

    return data


def _candle_end_timestamp(timestamp: float, timeframe: str) -> float:
    if timeframe == "MN1":
        opened = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        if opened.month == 12:
            next_month = datetime(opened.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            next_month = datetime(
                opened.year, opened.month + 1, 1, tzinfo=timezone.utc
            )
        return next_month.timestamp()

    seconds = {
        "M1": 60,
        "M3": 3 * 60,
        "M5": 5 * 60,
        "M15": 15 * 60,
        "M30": 30 * 60,
        "H1": 60 * 60,
        "H4": 4 * 60 * 60,
        "D1": 24 * 60 * 60,
        "W1": 7 * 24 * 60 * 60,
    }.get(timeframe)
    if seconds is None:
        raise ValueError(f"Unsupported historical timeframe: {timeframe}")
    return timestamp + seconds


async def fetch_historical_ohlcv(
    timeframe: str,
    *,
    now: float = None,
) -> Optional["OHLCVData"]:
    """Fetch only real, completed historical candles; never use simulation."""
    if timeframe not in BACKTEST_HISTORY_RANGES:
        raise ValueError(f"Unsupported historical timeframe: {timeframe}")

    data = await _fetch_yahoo_ohlcv_raw(
        timeframe,
        data_range=BACKTEST_HISTORY_RANGES[timeframe],
        include_live_spot=True,
    )
    if (
        data is None
        or data.is_simulated
        or not data.timestamps
        or len(data.timestamps) != len(data.closes)
        or data.price_source != "spot"
        or data.candle_source != "spot_normalized_futures"
    ):
        logger.warning(
            "Historical replay unavailable for %s — validated spot-normalized "
            "candles and aligned timestamps are required.",
            timeframe,
        )
        return None

    cutoff = float(now if now is not None else time.time())
    completed_indices = [
        index
        for index, opened_at in enumerate(data.timestamps)
        if _candle_end_timestamp(float(opened_at), timeframe) <= cutoff
    ]
    if not completed_indices:
        logger.warning("No completed historical candles available for %s.", timeframe)
        return None

    # Keep provider order and all completed rows; market closures naturally
    # create timestamp gaps and must not be filled with guessed candles.
    return OHLCVData(
        [data.opens[i] for i in completed_indices],
        [data.highs[i] for i in completed_indices],
        [data.lows[i] for i in completed_indices],
        [data.closes[i] for i in completed_indices],
        [data.volumes[i] for i in completed_indices],
        spot_price=data.closes[completed_indices[-1]],
        is_simulated=False,
        timestamps=[data.timestamps[i] for i in completed_indices],
        fetched_at=data.fetched_at,
        price_source="spot",
        candle_source="spot_normalized_futures",
        symbol=data.symbol,
    )


def _simulate_ohlcv(timeframe: str, n: int = 80) -> "OHLCVData":
    """
    Generate realistic simulated OHLCV data seeded on the current time bucket.
    Used only for non-actionable display when verified candles are unavailable.
    Produces a plausible random-walk chart around ~3,300 USD for chart rendering.
    """
    # Seed is stable per timeframe + 4-hour bucket so results are consistent
    bucket = int(time.time() // (4 * 3600))
    rng = random.Random(f"{timeframe}:{bucket}")

    # Base price — use last cached price if available, else 3300
    base = 3300.0
    for tf_key, (cached, _) in _ohlcv_cache.items():
        if cached and cached.price and cached.price > 500:
            base = cached.price
            break

    tf_volatility = {
        "M1": 0.00035, "M3": 0.00055,
        "M5": 0.0008, "M15": 0.0015, "M30": 0.0025,
        "H1": 0.004,  "H4": 0.010,   "D1":  0.018,
        "W1": 0.035, "MN1": 0.070,
    }.get(timeframe, 0.004)

    opens, highs, lows, closes, volumes = [], [], [], [], []
    price = base * rng.uniform(0.985, 1.015)

    for _ in range(n):
        move = rng.gauss(0, tf_volatility) * price
        open_p  = price
        close_p = price + move
        wick_h  = abs(move) * rng.uniform(0.3, 1.5)
        wick_l  = abs(move) * rng.uniform(0.3, 1.5)
        high_p  = max(open_p, close_p) + wick_h
        low_p   = min(open_p, close_p) - wick_l
        vol     = rng.uniform(800, 4000)

        opens.append(round(open_p, 2))
        highs.append(round(high_p, 2))
        lows.append(round(low_p, 2))
        closes.append(round(close_p, 2))
        volumes.append(round(vol))
        price = close_p

    return OHLCVData(opens, highs, lows, closes, volumes, spot_price=closes[-1],
                     is_simulated=True, price_source="simulated",
                     candle_source="simulated")


def invalidate_cache(timeframe: str = None) -> None:
    """Force-expire OHLCV cache — call after a trade alert or hard refresh."""
    global _price_cache, _price_bbo_cache, _price_source_cache
    if timeframe:
        _ohlcv_cache.pop(timeframe, None)
    else:
        _ohlcv_cache.clear()
    _price_cache = (0.0, 0.0)
    _price_bbo_cache = (0.0, 0.0, 0.0)
    _price_source_cache = "unavailable"


def invalidate_price_cache() -> None:
    """Force the next request to read a fresh live spot quote."""
    global _price_cache, _price_bbo_cache, _price_source_cache
    _price_cache = (0.0, 0.0)
    _price_bbo_cache = (0.0, 0.0, 0.0)
    _price_source_cache = "unavailable"
