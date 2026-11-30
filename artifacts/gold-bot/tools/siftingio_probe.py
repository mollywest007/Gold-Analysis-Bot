"""Bounded, read-only SiftingIO XAUUSD test; never used by the live bot."""

import argparse
import asyncio
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp


API_BASE = "https://api.sifting.io"
WS_BASE = "wss://stream.sifting.io/ws/v1"
SYMBOL = "XAUUSD"
INTERVALS = {"1m": 60, "5m": 300, "15m": 900}
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _parse_timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _normalize_bar(row: Dict[str, Any]) -> Optional[Dict[str, float]]:
    try:
        timestamp = float(row["t"])
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        values = {
            "t": timestamp,
            "o": float(row["o"]),
            "h": float(row["h"]),
            "l": float(row["l"]),
            "c": float(row["c"]),
            "v": float(row.get("v") or 0),
        }
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values.values()):
        return None
    if min(values[key] for key in ("o", "h", "l", "c")) <= 0:
        return None
    if values["l"] > min(values["o"], values["c"]):
        return None
    if values["h"] < max(values["o"], values["c"]):
        return None
    return values


def normalize_payload(payload: Any, interval: str, received_at: float) -> Dict[str, Any]:
    """Normalize the documented {data, meta} format without trusting bad rows."""
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "response is not a JSON object"}
    rows = payload.get("data")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    if not isinstance(rows, list):
        return {
            "ok": False,
            "interval": interval,
            "symbol": meta.get("symbol"),
            "as_of": _parse_timestamp(meta.get("as_of")),
            "reason": str(payload.get("message") or payload.get("error") or "bars missing"),
            "code": payload.get("code"),
        }
    bars = [bar for row in rows if isinstance(row, dict)
            for bar in [_normalize_bar(row)] if bar is not None]
    bars.sort(key=lambda bar: bar["t"])
    as_of = _parse_timestamp(meta.get("as_of"))
    seconds = INTERVALS[interval]
    newest = bars[-1] if bars else None
    return {
        "ok": bool(bars),
        "reason": "" if bars else "no valid OHLC bars returned",
        "symbol": meta.get("symbol"),
        "interval": meta.get("interval"),
        "as_of": as_of,
        "as_of_age_seconds": max(0.0, received_at - as_of) if as_of else None,
        "bar_count": len(bars),
        "latest_bar": newest,
        "latest_bar_open_utc": _utc_iso(newest["t"]) if newest else None,
        "latest_bar_end_age_seconds": (
            max(0.0, received_at - (newest["t"] + seconds)) if newest else None
        ),
        "bars": bars,
    }


async def fetch_bars(
    session: aiohttp.ClientSession, api_key: str, interval: str
) -> Dict[str, Any]:
    now = time.time()
    start = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    url = f"{API_BASE}/v1/hist/commodities/{SYMBOL}/bars"
    params = {"start": start, "interval": interval, "order": "desc", "limit": "20"}
    headers = {
        "X-API-Key": api_key,
        "Accept-Encoding": "gzip",
        "Accept": "application/json",
    }
    started = time.monotonic()
    try:
        async with session.get(
            url,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            received_at = time.time()
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            quota_headers = {
                key.lower(): value
                for key, value in response.headers.items()
                if key.lower().startswith(("x-ratelimit-", "ratelimit-"))
            }
            if response.status != 200:
                try:
                    body = await response.json(content_type=None)
                except Exception:
                    body = {}
                message = ""
                code = None
                if isinstance(body, dict):
                    code = body.get("code")
                    message = str(body.get("message") or body.get("error") or "")
                return {
                    "ok": False,
                    "interval": interval,
                    "http_status": response.status,
                    "code": code,
                    "reason": message[:240] or "provider returned an error",
                    "retry_after": response.headers.get("Retry-After"),
                    "latency_ms": elapsed_ms,
                    "rate_limit_headers": quota_headers,
                    "received_at": received_at,
                }
            try:
                payload = await response.json(content_type=None)
            except Exception:
                return {
                    "ok": False,
                    "interval": interval,
                    "http_status": response.status,
                    "reason": "provider response was not valid JSON",
                    "latency_ms": elapsed_ms,
                    "rate_limit_headers": quota_headers,
                    "received_at": received_at,
                }
            result = normalize_payload(payload, interval, received_at)
            result.update({
                "http_status": response.status,
                "latency_ms": elapsed_ms,
                "rate_limit_headers": quota_headers,
                "received_at": received_at,
            })
            return result
    except Exception as error:
        # Do not print exception text: it can contain request details.
        return {
            "ok": False,
            "interval": interval,
            "reason": f"request failed ({type(error).__name__})",
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }


def _bar_summary(result: Dict[str, Any]) -> Dict[str, Any]:
    summary = {key: value for key, value in result.items() if key != "bars"}
    latest = summary.get("latest_bar")
    if latest:
        summary["latest_bar"] = {
            **latest,
            "open_utc": _utc_iso(latest["t"]),
        }
    return summary


def _price_comparison(
    sifting: Dict[str, Any],
    swissquote: Optional[float],
    twelve_data: Any,
) -> Dict[str, Any]:
    latest = sifting.get("latest_bar")
    output: Dict[str, Any] = {"swissquote_mid": swissquote}
    if latest and swissquote:
        output["sifting_1m_close_minus_swissquote"] = round(
            latest["c"] - swissquote, 4
        )
        output["sifting_1m_close_quote_gap"] = round(
            abs(latest["c"] - swissquote), 4
        )
    if latest and twelve_data and getattr(twelve_data, "closes", None):
        td_timestamps = getattr(twelve_data, "timestamps", []) or []
        td_closes = twelve_data.closes
        target = latest["t"]
        candidate_index = min(
            range(min(len(td_timestamps), len(td_closes))),
            key=lambda index: abs(float(td_timestamps[index]) - target),
            default=None,
        )
        if candidate_index is not None:
            td_timestamp = float(td_timestamps[candidate_index])
            td_close = float(td_closes[candidate_index])
            output["twelve_data_matched_bar_open_utc"] = _utc_iso(td_timestamp)
            output["twelve_data_matched_bar_time_gap_seconds"] = round(
                abs(td_timestamp - target), 1
            )
            output["twelve_data_matched_1m_close"] = td_close
            output["sifting_minus_twelve_data_close"] = round(
                latest["c"] - td_close, 4
            )
        else:
            output["twelve_data_matched_bar"] = "no timestamps available"
    else:
        output["twelve_data_matched_bar"] = "not available"
    return output


async def _existing_provider_snapshot() -> Dict[str, Any]:
    """Use the bot's quota-aware Twelve Data helper and its Swissquote quote."""
    from src.analysis import market_data

    before = market_data.get_twelve_data_usage_snapshot()
    async with aiohttp.ClientSession() as session:
        swissquote = await market_data._fetch_swissquote(session)
    twelve = await market_data._fetch_twelve_data_group("minute")
    after = market_data.get_twelve_data_usage_snapshot()
    return {
        "swissquote_mid": swissquote,
        "twelve_data": twelve,
        "twelve_data_ledger_before": before,
        "twelve_data_ledger_after": after,
        "twelve_data_credits_used_by_probe": max(
            0, int(after["requests_today"]) - int(before["requests_today"])
        ),
    }


async def sample_websocket(api_key: str, duration_seconds: int) -> Dict[str, Any]:
    """Open one bounded commodity stream and record connection/tick evidence."""
    url = f"{WS_BASE}?key={api_key}"
    summary: Dict[str, Any] = {
        "duration_seconds_requested": duration_seconds,
        "connected": False,
        "subscription_acknowledged": False,
        "ticks": 0,
        "errors": [],
        "first_tick_utc": None,
        "last_tick_utc": None,
        "last_tick_age_seconds": None,
        "max_tick_gap_seconds": None,
        "max_tick_delivery_lag_ms": None,
        "closed_early": False,
    }
    tick_receipts: List[float] = []
    delivery_lags: List[float] = []
    deadline = time.monotonic() + duration_seconds
    try:
        timeout = aiohttp.ClientTimeout(total=duration_seconds + 20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(
                url, heartbeat=25, receive_timeout=12, max_msg_size=64 * 1024
            ) as ws:
                summary["connected"] = True
                await ws.send_json({
                    "op": "subscribe",
                    "product": "com",
                    "symbols": [SYMBOL],
                })
                while time.monotonic() < deadline:
                    try:
                        message = await ws.receive(timeout=min(
                            10, max(1, deadline - time.monotonic())
                        ))
                    except asyncio.TimeoutError:
                        continue
                    if message.type == aiohttp.WSMsgType.TEXT:
                        try:
                            frame = json.loads(message.data)
                        except (TypeError, json.JSONDecodeError):
                            summary["errors"].append("non-JSON frame")
                            continue
                        if not isinstance(frame, dict):
                            continue
                        frame_type = frame.get("f")
                        if frame_type == "ack":
                            summary["subscription_acknowledged"] = True
                        elif frame_type == "error":
                            summary["errors"].append(str(frame.get("code") or "provider error"))
                        elif frame_type == "tick":
                            if str(frame.get("s", "")).upper() not in {
                                SYMBOL, "XAU/USD", "XAUUSD"
                            }:
                                continue
                            receipt = time.time()
                            tick_receipts.append(receipt)
                            summary["ticks"] += 1
                            tick_timestamp = frame.get("t")
                            try:
                                tick_timestamp = float(tick_timestamp)
                                if tick_timestamp > 10_000_000_000:
                                    tick_timestamp /= 1000
                                delivery_lags.append(max(
                                    0.0, (receipt - tick_timestamp) * 1000
                                ))
                            except (TypeError, ValueError):
                                pass
                        elif frame_type == "pong":
                            continue
                    elif message.type in {
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                    }:
                        summary["closed_early"] = time.monotonic() < deadline
                        summary["close_code"] = ws.close_code
                        break
                    elif message.type == aiohttp.WSMsgType.ERROR:
                        summary["errors"].append("websocket transport error")
                        summary["closed_early"] = True
                        break
    except Exception as error:
        # Exception messages can include the key-bearing URL; expose type only.
        summary["errors"].append(f"connection failed ({type(error).__name__})")
    finally:
        if tick_receipts:
            summary["first_tick_utc"] = _utc_iso(tick_receipts[0])
            summary["last_tick_utc"] = _utc_iso(tick_receipts[-1])
            summary["last_tick_age_seconds"] = round(
                max(0.0, time.time() - tick_receipts[-1]), 1
            )
            if len(tick_receipts) > 1:
                summary["max_tick_gap_seconds"] = round(max(
                    later - earlier
                    for earlier, later in zip(tick_receipts, tick_receipts[1:])
                ), 2)
        if delivery_lags:
            summary["max_tick_delivery_lag_ms"] = round(max(delivery_lags), 1)
    return summary


async def run_probe(ws_seconds: int, refresh_wait_seconds: int,
                    compare_twelve: bool) -> Dict[str, Any]:
    api_key = os.environ.get("SIFTINGIO_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("SIFTINGIO_API_KEY is not configured in this runtime")

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        initial = {}
        for interval in INTERVALS:
            initial[interval] = await fetch_bars(session, api_key, interval)

    provider_snapshot = (
        await _existing_provider_snapshot()
        if compare_twelve else {"swissquote_mid": None, "twelve_data": None}
    )
    result: Dict[str, Any] = {
        "scope": "isolated read-only diagnostic; not connected to live signal path",
        "test_started_utc": _utc_iso(time.time()),
        "rest_initial": {
            interval: _bar_summary(data) for interval, data in initial.items()
        },
        "rest_requests_initial": len(initial),
        "existing_providers": {
            "swissquote_mid": provider_snapshot.get("swissquote_mid"),
            "twelve_data_ledger_before": provider_snapshot.get(
                "twelve_data_ledger_before"
            ),
            "twelve_data_ledger_after_initial": provider_snapshot.get(
                "twelve_data_ledger_after"
            ),
            "twelve_data_credits_used_by_probe": provider_snapshot.get(
                "twelve_data_credits_used_by_probe", 0
            ),
        },
        "price_comparison": _price_comparison(
            initial["1m"],
            provider_snapshot.get("swissquote_mid"),
            provider_snapshot.get("twelve_data"),
        ),
    }

    # Hold exactly one WebSocket connection; no reconnect loop or paid endpoint.
    ws_task = asyncio.create_task(sample_websocket(api_key, ws_seconds))
    await asyncio.sleep(refresh_wait_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        refreshed = await fetch_bars(session, api_key, "1m")
    result["rest_refresh_1m"] = _bar_summary(refreshed)
    result["rest_refresh_wait_seconds"] = refresh_wait_seconds
    old_bar = initial["1m"].get("latest_bar")
    new_bar = refreshed.get("latest_bar")
    result["one_minute_update_observation"] = {
        "same_latest_bar_open": bool(
            old_bar and new_bar and old_bar["t"] == new_bar["t"]
        ),
        "latest_bar_open_advanced": bool(
            old_bar and new_bar and new_bar["t"] > old_bar["t"]
        ),
        "close_changed_same_bar": bool(
            old_bar and new_bar and old_bar["t"] == new_bar["t"]
            and old_bar["c"] != new_bar["c"]
        ),
        "price_change": (
            round(new_bar["c"] - old_bar["c"], 4)
            if old_bar and new_bar else None
        ),
    }
    result["websocket"] = await ws_task
    result["siftingio_rest_requests_attempted"] = 4
    result["test_finished_utc"] = _utc_iso(time.time())
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ws-seconds", type=int, default=300,
        help="bounded WebSocket test duration (default: 300; max: 300)",
    )
    parser.add_argument(
        "--refresh-wait-seconds", type=int, default=65,
        help="delay before the single 1m recheck (default: 65; max: 120)",
    )
    parser.add_argument(
        "--skip-twelve", action="store_true",
        help="do not make a Twelve Data comparison request",
    )
    args = parser.parse_args()
    if not 0 <= args.ws_seconds <= 300:
        parser.error("--ws-seconds must be between 0 and 300")
    if not 1 <= args.refresh_wait_seconds <= 120:
        parser.error("--refresh-wait-seconds must be between 1 and 120")
    try:
        result = asyncio.run(run_probe(
            args.ws_seconds, args.refresh_wait_seconds, not args.skip_twelve
        ))
    except RuntimeError as error:
        print(json.dumps({"ok": False, "error": str(error)}, indent=2))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
