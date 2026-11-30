import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.analysis import siftingio_feed


def _payload(now, *, group="minute", count=60, symbol="XAUUSD", interval=None):
    config = siftingio_feed.SIFTINGIO_GROUPS[group]
    bar_seconds = config["bar_seconds"]
    latest_complete_open = int(now // bar_seconds) * bar_seconds - bar_seconds
    rows = []
    for index in range(count):
        opened = latest_complete_open - (count - index - 1) * bar_seconds
        close = 3650.0 + index * 0.01
        rows.append({
            "t": opened * 1000,
            "o": close - 0.02,
            "h": close + 0.10,
            "l": close - 0.10,
            "c": close,
            "v": 0,
        })
    # Include a current, unfinished bar to confirm the parser drops it.
    current_open = int(now // bar_seconds) * bar_seconds
    rows.append({
        "t": current_open * 1000,
        "o": 3650.0,
        "h": 3651.0,
        "l": 3649.0,
        "c": 3650.5,
        "v": 1,
    })
    return {
        "meta": {
            "symbol": symbol,
            "interval": interval or config["interval"],
            "as_of": datetime.fromtimestamp(
                now, timezone.utc
            ).isoformat(),
        },
        "data": rows,
    }


class SiftingIOFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.usage_patch = patch.object(
            siftingio_feed,
            "SIFTINGIO_USAGE_PATH",
            os.path.join(self.temp_dir.name, "siftingio_usage.json"),
        )
        self.usage_patch.start()
        siftingio_feed.reset_state_for_tests()

    def tearDown(self):
        siftingio_feed.reset_state_for_tests()
        self.usage_patch.stop()
        self.temp_dir.cleanup()

    def test_parser_keeps_only_valid_completed_spot_candles(self):
        now = 1_800_000_012.0
        parsed, reason = siftingio_feed._parse_payload(
            _payload(now, count=60),
            "minute",
            fetched_at=now,
        )

        self.assertEqual(reason, "")
        self.assertIsNotNone(parsed)
        self.assertEqual(len(parsed), 60)
        self.assertLessEqual(
            parsed.timestamps[-1] + 60,
            now,
        )
        self.assertEqual(parsed.interval, "1m")
        self.assertEqual(parsed.symbol, "XAU/USD")

    def test_parser_rejects_wrong_symbol_interval_and_stale_bars(self):
        now = 1_800_000_012.0
        wrong_symbol, reason = siftingio_feed._parse_payload(
            _payload(now, symbol="GC=F"),
            "minute",
            fetched_at=now,
        )
        self.assertIsNone(wrong_symbol)
        self.assertIn("wrong symbol", reason)

        wrong_interval, reason = siftingio_feed._parse_payload(
            _payload(now, interval="5m"),
            "minute",
            fetched_at=now,
        )
        self.assertIsNone(wrong_interval)
        self.assertIn("wrong interval", reason)

        old_payload = _payload(now, count=60)
        for row in old_payload["data"]:
            row["t"] -= 600_000
        stale, reason = siftingio_feed._parse_payload(
            old_payload,
            "minute",
            fetched_at=now,
        )
        self.assertIsNone(stale)
        self.assertIn("stale", reason)

    def test_parser_rejects_stale_metadata_even_when_rows_are_new(self):
        now = 1_800_000_012.0
        payload = _payload(now, count=60)
        payload["meta"]["as_of"] = datetime.fromtimestamp(
            now - 600, timezone.utc
        ).isoformat()
        parsed, reason = siftingio_feed._parse_payload(
            payload,
            "minute",
            fetched_at=now,
        )

        self.assertIsNone(parsed)
        self.assertIn("metadata is stale", reason)

    def test_monthly_request_budget_is_persisted_and_fails_closed(self):
        now = 1_800_000_000.0
        with patch.object(siftingio_feed, "SIFTINGIO_MONTHLY_REQUEST_LIMIT", 2), \
             patch.object(siftingio_feed, "SIFTINGIO_MIN_REQUEST_INTERVAL", 0):
            self.assertEqual(
                siftingio_feed._reserve_request(now, "minute"),
                (True, "", 0.0),
            )
            self.assertEqual(
                siftingio_feed._reserve_request(now + 1, "minute"),
                (True, "", 0.0),
            )
            allowed, reason, _ = siftingio_feed._reserve_request(
                now + 2, "minute"
            )
            snapshot = siftingio_feed.get_siftingio_usage_snapshot(now + 2)

        self.assertFalse(allowed)
        self.assertEqual(reason, "monthly safety limit reached")
        self.assertEqual(snapshot["requests_this_month"], 2)
        self.assertTrue(snapshot["limit_reached"])

    def test_request_pacing_is_shared_across_groups(self):
        now = 1_800_000_000.0
        with patch.object(siftingio_feed, "SIFTINGIO_MIN_REQUEST_INTERVAL", 13):
            self.assertTrue(
                siftingio_feed._reserve_request(now, "minute")[0]
            )
            allowed, reason, wait = siftingio_feed._reserve_request(
                now + 5, "hour"
            )
            self.assertFalse(allowed)
            self.assertEqual(reason, "provider request pacing")
            self.assertEqual(wait, 8)
            self.assertTrue(
                siftingio_feed._reserve_request(now + 13, "hour")[0]
            )

    def test_successful_group_does_not_hide_another_groups_failure(self):
        now = time.time()
        with patch.object(
            siftingio_feed.time,
            "time",
            side_effect=[now, now, now + 1, now + 1],
        ):
            siftingio_feed.set_health("unavailable", "minute", "stale minute bars")
            siftingio_feed.set_health("available", "day")

        snapshot = siftingio_feed.get_siftingio_health_snapshot()
        self.assertEqual(snapshot["status"], "unavailable")
        self.assertEqual(snapshot["group"], "minute")
        self.assertIn("stale", snapshot["reason"])

    async def test_fetch_group_caches_verified_response_and_counts_one_call(self):
        now = 1_800_000_012.0
        payload = _payload(now, count=60)
        with patch.dict(os.environ, {"SIFTINGIO_API_KEY": "test-key"}), \
             patch.object(
                 siftingio_feed,
                 "_request_group",
                 new=AsyncMock(return_value=(payload, 200)),
             ) as request:
            with patch.object(siftingio_feed.time, "time", return_value=now):
                first = await siftingio_feed.fetch_group("minute")
                second = await siftingio_feed.fetch_group("minute")

        self.assertIs(first, second)
        self.assertEqual(request.await_count, 1)
        self.assertEqual(
            siftingio_feed.get_siftingio_usage_snapshot(now)[
                "requests_this_month"
            ],
            1,
        )

    async def test_provider_monthly_quota_stops_requests_until_month_reset(self):
        now = 1_800_000_012.0
        with patch.dict(os.environ, {"SIFTINGIO_API_KEY": "test-key"}), \
             patch.object(
                 siftingio_feed,
                 "_request_group",
                 new=AsyncMock(return_value=(
                     {"code": "monthly_quota_exceeded"}, 429
                 )),
             ) as request:
            with patch.object(siftingio_feed.time, "time", return_value=now):
                result = await siftingio_feed.fetch_group("minute")
                snapshot = siftingio_feed.get_siftingio_health_snapshot()
                retry_result = await siftingio_feed.fetch_group("minute")

        self.assertIsNone(result)
        self.assertEqual(snapshot["status"], "quota_exhausted")
        self.assertTrue(snapshot["provider_quota_exhausted"])
        self.assertIsNone(retry_result)
        request.assert_awaited_once()

if __name__ == "__main__":
    unittest.main()
