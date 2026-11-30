import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.siftingio_probe import normalize_payload


class SiftingIOProbeTests(unittest.TestCase):
    def test_normalizes_bars_and_epoch_milliseconds(self):
        result = normalize_payload({
            "meta": {
                "symbol": "XAUUSD",
                "interval": "1m",
                "as_of": "2026-11-30T14:00:01Z",
            },
            "data": [
                {"t": 1796047200000, "o": 3650, "h": 3652, "l": 3649,
                 "c": 3651, "v": 0},
            ],
        }, "1m", 1796047202)

        self.assertTrue(result["ok"])
        self.assertEqual(result["bar_count"], 1)
        self.assertAlmostEqual(result["latest_bar"]["t"], 1796047200)
        self.assertEqual(result["latest_bar"]["c"], 3651)
        self.assertEqual(result["symbol"], "XAUUSD")

    def test_rejects_invalid_ohlc_rows(self):
        result = normalize_payload({
            "meta": {},
            "data": [
                {"t": 1796047200000, "o": 3650, "h": 3648, "l": 3649,
                 "c": 3651, "v": 0},
                {"t": 1796047260000, "o": 3650, "h": 3652, "l": 3649,
                 "c": 3651, "v": 0},
            ],
        }, "1m", 1796047261)

        self.assertTrue(result["ok"])
        self.assertEqual(result["bar_count"], 1)
        self.assertEqual(result["latest_bar"]["t"], 1796047260)

    def test_empty_error_payload_is_not_reported_as_candles(self):
        result = normalize_payload(
            {"code": "data_unavailable", "message": "No data", "data": None},
            "15m",
            1796047261,
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "data_unavailable")
        self.assertEqual(result["interval"], "15m")


if __name__ == "__main__":
    unittest.main()
