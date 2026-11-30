"""Tests for the verified, quota-limited live XAU/USD candle feed."""
import asyncio
import json
import math
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.alerts import _post_entry_tf_extremes
from src.analysis import market_data
from src.analysis.market_data import OHLCVData
from src.analysis.weighted.engine import _data_is_spot_normalized


class TwelveDataFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.usage_path_patch = patch.object(
            market_data,
            "TWELVE_DATA_USAGE_PATH",
            os.path.join(self.temp_dir.name, "usage.json"),
        )
        self.usage_path_patch.start()
        self.original_cache = dict(market_data._twelve_data_cache)
        market_data._twelve_data_cache.clear()
        self.original_health = dict(market_data._twelve_data_health)
        self.original_retry_at = dict(market_data._twelve_data_retry_at)
        self.original_failure_count = dict(market_data._twelve_data_failure_count)
        market_data._twelve_data_health.update({
            "status": "unknown",
            "reason": "",
            "group": None,
            "updated_at": 0.0,
            "utc_date": "",
        })
        market_data._twelve_data_retry_at.clear()
        market_data._twelve_data_failure_count.clear()

    def tearDown(self):
        market_data._twelve_data_cache.clear()
        market_data._twelve_data_cache.update(self.original_cache)
        market_data._twelve_data_health.clear()
        market_data._twelve_data_health.update(self.original_health)
        market_data._twelve_data_retry_at.clear()
        market_data._twelve_data_retry_at.update(self.original_retry_at)
        market_data._twelve_data_failure_count.clear()
        market_data._twelve_data_failure_count.update(self.original_failure_count)
        self.usage_path_patch.stop()
        self.temp_dir.cleanup()

    def test_live_history_and_refresh_budget_fit_below_free_tier_limit(self):
        daily_calls = sum(
            math.ceil(24 * 60 * 60 / config["refresh_seconds"])
            for config in market_data.TWELVE_DATA_GROUPS.values()
        )

        self.assertEqual(market_data.TWELVE_DATA_GROUPS["minute"]["outputsize"], 5000)
        self.assertEqual(market_data.TWELVE_DATA_GROUPS["hour"]["outputsize"], 1500)
        self.assertEqual(daily_calls, 781)
        self.assertGreater(daily_calls, market_data.TWELVE_DATA_DAILY_REQUEST_LIMIT)
        self.assertLess(daily_calls, 800)
        self.assertLess(market_data.TWELVE_DATA_DAILY_REQUEST_LIMIT, 800)
        self.assertLessEqual(
            75 + market_data.TWELVE_DATA_GROUPS["minute"]["refresh_seconds"] + 5,
            market_data.TWELVE_DATA_MAX_CANDLE_AGE_SECONDS,
        )

    def test_scan_credit_estimate_counts_unique_uncached_groups(self):
        self.assertEqual(
            market_data.estimate_twelve_data_credits(["M30", "M15", "M3"]),
            1,
        )
        self.assertEqual(
            market_data.estimate_twelve_data_credits(
                ["M30", "M15", "M3"], cached_groups={"minute"}
            ),
            0,
        )
        self.assertEqual(
            market_data.estimate_twelve_data_credits(
                ["M30", "M15", "M3"], cached_timeframes={"M30", "M15", "M3"}
            ),
            0,
        )
        self.assertEqual(
            market_data.estimate_twelve_data_credits(["H4", "H1", "D1"]),
            3,
        )
        self.assertEqual(
            market_data.twelve_data_request_groups(["MN1", "W1", "D1"]),
            ("day", "month", "week"),
        )

    @staticmethod
    def _payload(*, now=None, count=120, group="minute"):
        now = float(now if now is not None else time.time())
        config = market_data.TWELVE_DATA_GROUPS[group]
        interval_seconds = config["bar_seconds"]
        latest = int(now // interval_seconds) * interval_seconds
        values = []
        for index in range(count):
            timestamp = latest - index * interval_seconds
            stamp = datetime.fromtimestamp(
                timestamp, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")
            close = 3650.0 + index * 0.01
            values.append({
                "datetime": stamp,
                "open": f"{close - 0.02:.2f}",
                "high": f"{close + 0.10:.2f}",
                "low": f"{close - 0.10:.2f}",
                "close": f"{close:.2f}",
                "volume": "0",
            })
        return {
            "status": "ok",
            "meta": {
                "symbol": "XAU/USD",
                "interval": config["interval"],
                "type": "Precious Metal",
            },
            "values": values,
        }

    def test_parser_sorts_real_spot_rows_and_preserves_source_identity(self):
        now = time.time()
        data = market_data._parse_twelve_data_payload(
            self._payload(now=now, count=120),
            "minute",
            fetched_at=now,
        )

        self.assertIsNotNone(data)
        self.assertEqual(len(data), 120)
        self.assertLess(data.timestamps[0], data.timestamps[-1])
        self.assertEqual(data.symbol, "XAU/USD")
        self.assertEqual(data.candle_source, "twelve_data_spot")
        self.assertEqual(data.price_source, "twelve_data")

    def test_parser_rejects_wrong_symbol_or_interval(self):
        now = time.time()
        payload = self._payload(now=now, count=60)
        payload["meta"]["symbol"] = "GC=F"
        self.assertIsNone(
            market_data._parse_twelve_data_payload(
                payload, "minute", fetched_at=now
            )
        )

        payload = self._payload(now=now, count=60)
        payload["meta"]["interval"] = "5min"
        self.assertIsNone(
            market_data._parse_twelve_data_payload(
                payload, "minute", fetched_at=now
            )
        )

    def test_parser_rejects_insufficient_or_future_candles(self):
        now = time.time()
        self.assertIsNone(
            market_data._parse_twelve_data_payload(
                self._payload(now=now, count=29),
                "minute",
                fetched_at=now,
            )
        )

        payload = self._payload(now=now, count=60)
        payload["values"][0]["datetime"] = datetime.fromtimestamp(
            now + 120, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")
        parsed = market_data._parse_twelve_data_payload(
            payload, "minute", fetched_at=now
        )
        self.assertIsNotNone(parsed)
        self.assertLessEqual(parsed.timestamps[-1], now + 5)

    def test_aggregation_uses_complete_contiguous_utc_bars(self):
        now = time.time()
        payload = self._payload(now=now, count=120)
        base = market_data._parse_twelve_data_payload(
            payload, "minute", fetched_at=now
        )
        result = market_data._aggregate_bars(base, 3)

        self.assertGreaterEqual(len(result), 30)
        self.assertEqual(result.candle_source, "twelve_data_spot")
        self.assertEqual(result.symbol, "XAU/USD")
        self.assertTrue(all(int(timestamp) % 180 == 0 for timestamp in result.timestamps))

        payload["values"] = [
            row for row in payload["values"]
            if _timestamp(row["datetime"]) % 180 != 60
        ]
        gapped = market_data._parse_twelve_data_payload(
            payload, "minute", fetched_at=now
        )
        aggregated = market_data._aggregate_bars(gapped, 3)
        self.assertLess(len(aggregated), len(result))

    async def test_live_fetch_uses_twelve_data_and_swissquote_without_basis_shift(self):
        now = time.time()
        base = market_data._parse_twelve_data_payload(
            self._payload(now=now, count=1200),
            "minute",
            fetched_at=now,
        )
        spot = base.closes[-1] + 1.25
        with patch.object(
            market_data,
            "_fetch_twelve_data_group",
            new=AsyncMock(return_value=base),
        ), patch.object(
            market_data,
            "get_gold_price",
            new=AsyncMock(return_value=spot),
        ):
            data = await market_data._fetch_ohlcv_raw("M15")

        self.assertIsNotNone(data)
        self.assertGreaterEqual(len(data), 30)
        self.assertEqual(data.price, spot)
        self.assertIn(data.closes[-1], base.closes)
        self.assertEqual(data.price_source, "spot")
        self.assertEqual(data.candle_source, "twelve_data_spot")
        self.assertEqual(data.symbol, "XAU/USD")

    async def test_live_fetch_rejects_spot_disagreement(self):
        now = time.time()
        base = market_data._parse_twelve_data_payload(
            self._payload(now=now, count=1200),
            "minute",
            fetched_at=now,
        )
        with patch.object(
            market_data,
            "_fetch_twelve_data_group",
            new=AsyncMock(return_value=base),
        ), patch.object(
            market_data,
            "get_gold_price",
            new=AsyncMock(return_value=base.closes[-1] + 20),
        ):
            data = await market_data._fetch_ohlcv_raw("M15")

        self.assertIsNone(data)

    async def test_live_fetch_rejects_delayed_minute_candles(self):
        now = time.time()
        payload = self._payload(now=now, count=1200)
        for row in payload["values"]:
            shifted = _timestamp(row["datetime"]) - 600
            row["datetime"] = datetime.fromtimestamp(
                shifted, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")
        base = market_data._parse_twelve_data_payload(
            payload, "minute", fetched_at=now
        )
        with patch.object(
            market_data,
            "_fetch_twelve_data_group",
            new=AsyncMock(return_value=base),
        ), patch.object(
            market_data,
            "get_gold_price",
            new=AsyncMock(return_value=base.closes[-1]),
        ) as price:
            data = await market_data._fetch_ohlcv_raw("M15")

        self.assertIsNone(data)
        price.assert_not_awaited()

    def test_quota_reservation_is_persisted_and_fails_closed(self):
        now = 1_800_000_000.0
        with patch.object(market_data, "TWELVE_DATA_DAILY_REQUEST_LIMIT", 2):
            self.assertEqual(
                market_data._reserve_twelve_data_request(now, group="minute"),
                (True, ""),
            )
            self.assertEqual(
                market_data._reserve_twelve_data_request(
                    now + 5, group="minute"
                ),
                (False, "provider request interval not reached"),
            )
            self.assertEqual(
                market_data._reserve_twelve_data_request(
                    now + 12, group="minute"
                ),
                (True, ""),
            )
            self.assertEqual(
                market_data._reserve_twelve_data_request(
                    now + 24, group="minute"
                ),
                (False, "daily safety limit reached"),
            )

        with open(market_data.TWELVE_DATA_USAGE_PATH, encoding="utf-8") as state_file:
            state = json.load(state_file)
        self.assertEqual(state["requests_today"], 2)
        self.assertEqual(state["requests_by_group"], {"minute": 2})

    def test_provider_reported_quota_is_persisted_and_blocks_new_requests(self):
        today = datetime.now(timezone.utc).date().isoformat()
        market_data._mark_twelve_data_provider_quota_exhausted(today)

        snapshot = market_data.get_twelve_data_usage_snapshot()
        self.assertTrue(snapshot["provider_quota_exhausted"])
        self.assertEqual(
            market_data._reserve_twelve_data_request(time.time() + 20),
            (False, "daily safety limit reached"),
        )

    async def test_quota_guard_reuses_only_still_fresh_cached_group(self):
        now = time.time()
        cached = market_data._parse_twelve_data_payload(
            self._payload(now=now), "minute", fetched_at=now - 200
        )
        market_data._twelve_data_cache["minute"] = cached
        market_data._twelve_data_health["utc_date"] = datetime.now(
            timezone.utc
        ).date().isoformat()
        with patch.dict(os.environ, {"TWELVE_DATA_API_KEY": "present"}), patch.object(
            market_data,
            "_reserve_twelve_data_request",
            return_value=(False, "daily safety limit reached"),
        ) as reserve:
            result = await market_data._fetch_twelve_data_group("minute")

        self.assertIs(result, cached)
        reserve.assert_called_once()
        self.assertEqual(
            market_data.get_twelve_data_health_snapshot()["status"],
            "quota_exhausted",
        )

    async def test_intraday_series_is_shared_and_api_key_stays_out_of_logs(self):
        now = time.time()
        payload = self._payload(now=now, count=120)
        key = "not-a-real-test-key"

        class FakeResponse:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def json(self, content_type=None):
                return payload

        class FakeSession:
            def __init__(self):
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            def get(self, *_args, **_kwargs):
                self.calls += 1
                return FakeResponse()

        session = FakeSession()
        with patch.dict(os.environ, {"TWELVE_DATA_API_KEY": key}), patch(
            "src.analysis.market_data.aiohttp.ClientSession",
            return_value=session,
        ), patch.object(
            market_data,
            "_reserve_twelve_data_request",
            return_value=(True, ""),
        ), self.assertLogs("src.analysis.market_data", level="INFO") as logs:
            first, second, third = await asyncio.gather(
                market_data._fetch_twelve_data_group("minute"),
                market_data._fetch_twelve_data_group("minute"),
                market_data._fetch_twelve_data_group("minute"),
            )

        self.assertIs(first, second)
        self.assertIs(first, third)
        self.assertEqual(session.calls, 1)
        self.assertRegex(
            "\n".join(logs.output),
            r"latest bar opened .+ \((forming|complete); open age \d+s\)",
        )

    async def test_provider_exception_does_not_log_api_key(self):
        key = "not-a-real-test-key"

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            def get(self, *_args, **_kwargs):
                raise RuntimeError(key)

        with patch.dict(os.environ, {"TWELVE_DATA_API_KEY": key}), patch(
            "src.analysis.market_data.aiohttp.ClientSession",
            return_value=FakeSession(),
        ), patch.object(
            market_data,
            "_reserve_twelve_data_request",
            return_value=(True, ""),
        ) as reserve, self.assertLogs(
            "src.analysis.market_data", level="WARNING"
        ) as logs:
            result = await market_data._fetch_twelve_data_group("minute")
            retry_result = await market_data._fetch_twelve_data_group("minute")

        self.assertIsNone(result)
        self.assertIsNone(retry_result)
        reserve.assert_called_once()
        self.assertNotIn(key, "\n".join(logs.output))

    def test_direct_spot_candles_are_valid_for_entry_and_exit_checks(self):
        now = time.time()
        candle_open = int(now // 900) * 900 - 900
        data = OHLCVData(
            [3650.0],
            [3654.0],
            [3648.0],
            [3652.0],
            [0.0],
            spot_price=3652.0,
            timestamps=[float(candle_open)],
            fetched_at=now,
            price_source="spot",
            candle_source="twelve_data_spot",
            symbol="XAU/USD",
        )
        self.assertTrue(_data_is_spot_normalized(data))
        self.assertEqual(
            _post_entry_tf_extremes(
                data,
                3652.0,
                candle_open,
                timeframe="M15",
                now=candle_open + 901,
            ),
            (3654.0, 3648.0),
        )
        data.is_simulated = True
        self.assertFalse(_data_is_spot_normalized(data))


def _timestamp(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    ).timestamp()


if __name__ == "__main__":
    unittest.main()
