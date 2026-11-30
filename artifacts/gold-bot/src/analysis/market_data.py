import asyncio
import logging
import math
import random
import time
from datetime import datetime, timezone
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

TF_PARAMS: Dict[str, Dict] = {
    "M1":  {"interval": "1m",  "range": "7d"},
    # Yahoo does not provide a dependable native 3-minute interval. M3 is
    # built from 1-minute candles below so Scalp Mode can still use it.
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
MAX_SPOT_SOURCE_DISAGREEMENT = 5.0
MAX_FUTURES_SPOT_DEVIATION = 100.0

_ohlcv_cache: Dict[str, Tuple["OHLCVData", float]] = {}
_price_cache: Tuple[float, float] = (0.0, 0.0)   # (price, timestamp)
_price_bbo_cache: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # bid, ask, timestamp
_price_source_cache = "unavailable"
_spot_source_conflicted = False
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


def _aggregate_bars(data: "OHLCVData", step: int) -> "OHLCVData":
    """Aggregate complete provider bars on stable UTC candle boundaries."""
    n    = len(data.closes)
    opens, highs, lows, closes, volumes, timestamps = [], [], [], [], [], []
    if data.timestamps and len(data.timestamps) == n:
        bucket_seconds = step * 60 if step == 3 else step * 3600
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
            if len(indices) != step:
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
                                    candle_source=data.candle_source)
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
    goldapi_result,
    reference: float = 0.0,
) -> tuple[Optional[float], str]:
    """Select Swissquote as the executable spot source and cross-check it.

    GoldAPI is only a consistency check. If the feeds disagree beyond the
    tolerance, return Swissquote for display and existing-position monitoring,
    but attach a reason so candle analysis can block new entries.
    """
    swissquote = (
        float(swissquote_result)
        if isinstance(swissquote_result, (int, float))
        and not isinstance(swissquote_result, bool)
        and 500 < float(swissquote_result) < 25000
        else None
    )
    goldapi = (
        float(goldapi_result)
        if isinstance(goldapi_result, (int, float))
        and not isinstance(goldapi_result, bool)
        and 500 < float(goldapi_result) < 25000
        else None
    )

    if swissquote is None:
        return None, "Swissquote spot quote unavailable"
    if (
        goldapi is not None
        and abs(swissquote - goldapi) > MAX_SPOT_SOURCE_DISAGREEMENT
    ):
        return (
            swissquote,
            "spot providers disagree by "
            f"${abs(swissquote - goldapi):.2f} "
            f"(limit ${MAX_SPOT_SOURCE_DISAGREEMENT:.2f})",
        )
    if reference > 0 and abs(swissquote - reference) > MAX_FUTURES_SPOT_DEVIATION:
        return None, "Swissquote spot quote is inconsistent with the recent reference"
    return swissquote, ""


def spot_source_conflicted() -> bool:
    """Whether the latest live spot cross-check blocks new entries."""
    return _spot_source_conflicted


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
    global _spot_source_conflicted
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
        # Swissquote is the executable XAU/USD reference. GoldAPI is only a
        # cross-check; never silently substitute it or GC=F for spot.
        swissquote_result, goldapi_result = await asyncio.gather(
            _fetch_swissquote(session),
            _fetch_goldapi(session),
            return_exceptions=True,
        )
        selected, rejection = _select_swissquote_spot(
            swissquote_result,
            goldapi_result,
            reference=cached_price if cached_price > 0 else 0.0,
        )
        if selected is not None:
            async with _cache_lock:
                _price_cache = (selected, time.time())
                _price_source_cache = "spot"
                _spot_source_conflicted = rejection.startswith(
                    "spot providers disagree"
                )
            if rejection:
                logger.warning(
                    "Using Swissquote spot %.2f for live price/exit monitoring; "
                    "new entries are blocked: %s",
                    selected,
                    rejection,
                )
            else:
                logger.info(f"Spot price (validated): {selected:.2f}")
            return selected

    async with _cache_lock:
        _price_cache = (0.0, 0.0)
        _price_bbo_cache = (0.0, 0.0, 0.0)
        _price_source_cache = "unavailable"
        _spot_source_conflicted = False
    logger.warning("Spot price unavailable; failing closed: %s", rejection)
    return 0.0


def get_cached_gold_quote(mid_price: float) -> dict:
    """Pair a validated price snapshot with source identity and fresh bid/ask.

    Yahoo GC=F is a futures proxy, not an executable XAU/USD quote. Its value
    remains available for chart context but must not be used to open or close
    an XAU/USD position.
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


# ─── Historical OHLCV ─────────────────────────────────────────────────────────

async def _fetch_ohlcv_raw(
    timeframe: str,
    *,
    data_range: str = None,
    include_live_spot: bool = True,
) -> Optional["OHLCVData"]:
    global _spot_source_conflicted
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
                # Fetch OHLCV and spot price concurrently for live analysis.
                ohlcv_resp, spot_results = await asyncio.gather(
                    session.get(
                        url,
                        headers=HEADERS,
                        timeout=aiohttp.ClientTimeout(total=12),
                    ),
                    asyncio.gather(
                        _fetch_swissquote(session),
                        _fetch_goldapi(session),
                        return_exceptions=True,
                    ),
                )
            else:
                # Historical replay uses the provider's internally consistent
                # futures series and does not need a current spot quote.
                ohlcv_resp = await session.get(
                    url,
                    headers=HEADERS,
                    timeout=aiohttp.ClientTimeout(total=20),
                )
                spot_results = []
            if include_live_spot:
                spot_price, spot_rejection = _select_swissquote_spot(
                    spot_results[0] if spot_results else None,
                    spot_results[1] if len(spot_results) > 1 else None,
                )
                _spot_source_conflicted = bool(
                    spot_price is not None
                    and spot_rejection.startswith("spot providers disagree")
                )
            else:
                spot_price, spot_rejection = None, ""
            if spot_rejection:
                logger.warning(
                    "[%s] Spot cross-check warning; entries will be suppressed: %s",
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

        # Normalize futures OHLCV to the Swissquote spot price by subtracting
        # the signed basis. If the independent spot cross-check disagrees,
        # retain the normalized chart for context but mark it non-actionable.
        basis = futures_last - spot_price if spot_price and spot_price > 0 else None
        candle_source = "yf_futures"
        if basis is not None and abs(basis) < 60:
            basis = futures_last - spot_price
            opens   = [round(o - basis, 2) for o in opens]
            highs   = [round(h - basis, 2) for h in highs]
            lows    = [round(l - basis, 2) for l in lows]
            closes  = [round(c - basis, 2) for c in closes]
            candle_source = (
                "spot_conflict" if _spot_source_conflicted
                else "spot_normalized_futures"
            )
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
    """Fetch with a timeframe-aware TTL; falls back to simulation if YF fails."""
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
        logger.warning(f"OHLCV fetch failed for {timeframe} — using simulation fallback.")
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

    data = await _fetch_ohlcv_raw(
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
    Used when Yahoo Finance is unreachable (e.g. weekend, network error).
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
