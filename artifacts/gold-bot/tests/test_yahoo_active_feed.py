import os
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.analysis import market_data
from src.analysis.market_data import OHLCVData


class YahooActiveFeedTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _yahoo_data(*, now=None, price_source="spot", candle_source="spot_normalized_futures"):
        now = float(now if now is not None else time.time())
        timestamps = [now - 15 * 60 * index for index in range(120, 0, -1)]
        opens = [3650.0] * len(timestamps)
        highs = [3652.0] * len(timestamps)
        lows = [3648.0] * len(timestamps)
        closes = [3651.0] * len(timestamps)
        volumes = [100] * len(timestamps)
        return OHLCVData(
            opens,
            highs,
            lows,
            closes,
            volumes,
            spot_price=3651.0,
            timestamps=timestamps,
            fetched_at=now,
            price_source=price_source,
            candle_source=candle_source,
            symbol="GC=F",
        )

    async def test_live_market_data_dispatches_to_yahoo_finance(self):
        data = self._yahoo_data()
        with patch.object(
            market_data,
            "_fetch_yahoo_ohlcv_raw",
            new=AsyncMock(return_value=data),
        ) as yahoo_fetch:
            result = await market_data._fetch_ohlcv_raw("M15")

        yahoo_fetch.assert_awaited_once_with(
            "M15",
            data_range=None,
            include_live_spot=True,
        )
        self.assertIs(result, data)
        self.assertEqual(result.candle_source, "spot_normalized_futures")
        self.assertEqual(result.price_source, "spot")
        self.assertEqual(
            market_data.get_live_candle_health_snapshot()["provider"],
            "Yahoo Finance",
        )
        self.assertEqual(
            market_data.get_live_candle_health_snapshot()["status"],
            "available",
        )

    async def test_unmatched_or_unverified_futures_are_not_live_spot_sources(self):
        data = self._yahoo_data(
            price_source="yf_futures",
            candle_source="yf_futures",
        )
        with patch.object(
            market_data,
            "_fetch_yahoo_ohlcv_raw",
            new=AsyncMock(return_value=data),
        ):
            result = await market_data._fetch_ohlcv_raw("M15")

        self.assertIs(result, data)
        self.assertFalse(
            market_data.is_verified_spot_candle_source(data.candle_source)
        )
        health = market_data.get_live_candle_health_snapshot()
        self.assertEqual(health["status"], "unavailable")

    async def test_yahoo_outage_is_recorded_without_a_simulated_signal_source(self):
        with patch.object(
            market_data,
            "_fetch_yahoo_ohlcv_raw",
            new=AsyncMock(return_value=None),
        ):
            result = await market_data._fetch_ohlcv_raw("M15")

        self.assertIsNone(result)
        health = market_data.get_live_candle_health_snapshot()
        self.assertEqual(health["status"], "unavailable")
        self.assertIn("Yahoo Finance", health["reason"])

    def test_only_swissquote_normalized_yahoo_candles_are_verified(self):
        self.assertTrue(
            market_data.is_verified_spot_candle_source(
                "spot_normalized_futures"
            )
        )
        self.assertFalse(
            market_data.is_verified_spot_candle_source("twelve_data_spot")
        )
        self.assertFalse(
            market_data.is_verified_spot_candle_source("siftingio_spot")
        )


if __name__ == "__main__":
    unittest.main()
