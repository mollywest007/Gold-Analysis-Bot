import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src import alerts


class FastExitMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.health_path_patch = patch.object(
            alerts,
            "MARKET_HEALTH_STATE_PATH",
            os.path.join(self.temp_dir.name, "health.json"),
        )
        self.health_path_patch.start()

    def tearDown(self):
        self.health_path_patch.stop()
        self.temp_dir.cleanup()

    async def test_pending_lifecycle_notice_retries_without_a_live_quote(self):
        bot = AsyncMock()
        context = SimpleNamespace(application=SimpleNamespace(bot=bot))
        pending = {
            "id": "pending-entry-notice",
            "direction": "BUY",
            "timeframe": "M15",
            "status": "open",
            "lifecycle_notification_pending": True,
            "lifecycle_notification_event": "ENTRY",
        }

        with patch.object(alerts, "_load", return_value={123}), \
             patch.object(
                 alerts.trade_tracker,
                 "get_pending_lifecycle_notifications",
                 return_value=[pending],
             ), \
             patch.object(
                 alerts,
                 "_send_lifecycle_notification",
                 new=AsyncMock(return_value=True),
             ) as send_lifecycle, \
             patch.object(
                 alerts,
                 "get_gold_price",
                 new=AsyncMock(return_value=0.0),
             ) as get_price, \
             patch.object(
                 __import__("src.market_hours", fromlist=["market_status"]),
                 "market_status",
                 return_value={"is_open": True},
             ):
            await alerts.check_open_trades_fast(context)

        send_lifecycle.assert_awaited_once_with(
            bot, {123}, pending, "ENTRY", 123
        )
        get_price.assert_awaited_once_with(force_refresh=True)

    async def test_fast_monitor_checks_open_trade_from_fresh_quote(self):
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))
        trade = {
            "id": "fast-sl",
            "account_id": "123",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 95.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "open",
        }
        check_trades = patch.object(
            alerts.trade_tracker, "check_trades", return_value=[]
        )

        with patch.object(alerts, "_load", return_value={123}), \
             patch.object(
                 alerts.trade_tracker,
                 "get_pending_lifecycle_notifications",
                 return_value=[],
             ), \
             patch.object(alerts, "_load_account_state", return_value=alerts.AccountAlertState()), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[trade]), \
             patch.object(
                 alerts,
                 "get_gold_price",
                 new=AsyncMock(return_value=94.8),
             ) as get_price, \
             patch.object(
                 alerts,
                 "get_cached_gold_quote",
                 return_value={
                     "symbol": "XAU/USD",
                     "source": "spot",
                     "bid": None,
                     "ask": None,
                 },
             ), \
             patch.object(alerts, "_save_signal_state"), \
             patch.object(
                 __import__("src.market_hours", fromlist=["market_status"]),
                 "market_status",
                 return_value={"is_open": True},
             ), \
             check_trades as checked:
            await alerts.check_open_trades_fast(context)

        get_price.assert_awaited_once_with(force_refresh=True)
        checked.assert_called_once_with(
            94.8,
            account_id=123,
            bid=None,
            ask=None,
            symbol="XAU/USD",
            price_source="spot",
        )

    async def test_live_quote_outage_alerts_once_and_sends_recovery(self):
        bot = AsyncMock()

        await alerts._notify_spot_quote_health(bot, {123}, available=False)
        await alerts._notify_spot_quote_health(bot, {123}, available=False)
        await alerts._notify_spot_quote_health(bot, {123}, available=True)

        self.assertEqual(bot.send_message.await_count, 2)
        self.assertIn(
            "Fresh Swissquote",
            bot.send_message.await_args_list[0].kwargs["text"],
        )
        self.assertIn(
            "available again",
            bot.send_message.await_args_list[1].kwargs["text"],
        )

    async def test_daily_quota_notice_is_deduplicated(self):
        bot = AsyncMock()
        snapshot = {
            "status": "quota_exhausted",
            "requests_today": 760,
            "daily_limit": 760,
            "requests_by_group": {"minute": 675, "hour": 48, "day": 24},
            "provider_quota_exhausted": False,
            "state_error": False,
        }

        with patch.object(
            alerts.market_data,
            "get_twelve_data_health_snapshot",
            return_value=snapshot,
        ):
            await alerts._notify_twelve_data_health(bot, {123})
            await alerts._notify_twelve_data_health(bot, {123})

        self.assertEqual(bot.send_message.await_count, 1)
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("760/760", text)
        self.assertIn("Open-trade price checks continue", text)


if __name__ == "__main__":
    unittest.main()