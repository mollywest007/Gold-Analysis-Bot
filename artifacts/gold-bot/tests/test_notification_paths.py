"""Regression tests for automatic notification delivery and retry behavior."""
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src import alerts


class NotificationPathTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.users_file = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self.users_file.close()
        with open(self.users_file.name, "w") as f:
            json.dump({"subscribers": [123], "disabled": []}, f)

        self.data_patch = patch.object(alerts, "DATA_PATH", self.users_file.name)
        self.data_patch.start()
        self.forming_patch = patch.object(alerts, "_forming_alert_sent", {})
        self.forming_patch.start()
        self.shift_patch = patch.object(alerts, "_momentum_shift_warned", {})
        self.shift_patch.start()
        self.lifecycle_pending_patch = patch.object(
            alerts.trade_tracker,
            "get_pending_lifecycle_notifications",
            return_value=[],
        )
        self.lifecycle_pending_patch.start()

    def tearDown(self):
        self.lifecycle_pending_patch.stop()
        self.shift_patch.stop()
        self.forming_patch.stop()
        self.data_patch.stop()
        os.unlink(self.users_file.name)

    async def test_auto_alert_analysis_uses_strict_consensus_path(self):
        analysis_result = object()
        with patch.object(
            alerts,
            "analyze",
            new=AsyncMock(return_value=analysis_result),
        ) as analyze_mock:
            result = await alerts._safe_analyze("M15", mode="scalp")

        self.assertIs(result, analysis_result)
        analyze_mock.assert_awaited_once_with(
            "M15",
            mode="scalp",
        )

    def test_simulated_ohlcv_is_never_used_for_exit_detection(self):
        simulated = SimpleNamespace(
            highs=[4405.0],
            lows=[4300.0],
            timestamps=[1786946400.0],
            is_simulated=True,
        )

        self.assertIsNone(
            alerts._post_entry_tf_extremes(
                simulated,
                current_price=4395.0,
                opened_at=1786946400.0,
            )
        )

    def test_stale_buy_entry_is_rejected_after_live_price_crosses_target(self):
        analysis = SimpleNamespace(
            action="BUY",
            entry=100.0,
            stop_loss=90.0,
            tp1=110.0,
            tp3=130.0,
            atr=5.0,
            price_source="spot",
            candle_source="spot_normalized_futures",
        )

        self.assertFalse(
            alerts._entry_price_is_currently_valid(analysis, 111.0)
        )
        self.assertTrue(
            alerts._entry_price_is_currently_valid(analysis, 101.0)
        )
        self.assertFalse(
            alerts._entry_price_is_currently_valid(analysis, 108.0)
        )

    def test_stale_sell_entry_is_rejected_after_live_price_crosses_target(self):
        analysis = SimpleNamespace(
            action="SELL",
            entry=100.0,
            stop_loss=110.0,
            tp1=90.0,
            tp3=70.0,
            atr=5.0,
            price_source="spot",
            candle_source="spot_normalized_futures",
        )

        self.assertFalse(
            alerts._entry_price_is_currently_valid(analysis, 89.0)
        )
        self.assertTrue(
            alerts._entry_price_is_currently_valid(analysis, 99.0)
        )

    def test_single_structural_tp_result_requires_verified_terminal_evidence(self):
        trade = {
            "status": "tp1_final_hit",
            "closed_at": 123.0,
            "close_reason": "take_profit",
        }

        self.assertTrue(alerts._is_verified_terminal_result(trade, "TP1_FINAL"))
        trade["close_reason"] = "stop_loss"
        self.assertFalse(alerts._is_verified_terminal_result(trade, "TP1_FINAL"))

    def test_exit_extremes_ignore_old_post_entry_wicks(self):
        data = SimpleNamespace(
            highs=[500.0, 111.0, 112.0, 113.0, 114.0],
            lows=[1.0, 99.0, 98.0, 97.0, 96.0],
            timestamps=[100.0, 200.0, 300.0, 400.0, 500.0],
            is_simulated=False,
            candle_source="spot_normalized_futures",
        )

        self.assertEqual(
            alerts._post_entry_tf_extremes(
                data,
                current_price=110.0,
                opened_at=150.0,
            ),
            (114.0, 96.0),
        )

    def test_old_post_entry_wick_is_not_reused_for_exit(self):
        data = SimpleNamespace(
            highs=[120.0, 111.0],
            lows=[80.0, 99.0],
            timestamps=[200.0, 300.0],
            is_simulated=False,
            candle_source="spot_normalized_futures",
        )

        self.assertEqual(
            alerts._post_entry_tf_extremes(
                data,
                current_price=100.0,
                opened_at=150.0,
            ),
            (111.0, 99.0),
        )

    def test_restart_recovery_replays_verified_post_entry_candles(self):
        data = SimpleNamespace(
            highs=[120.0, 111.0],
            lows=[80.0, 99.0],
            timestamps=[100.0, 200.0],
            is_simulated=False,
            candle_source="spot_normalized_futures",
        )

        self.assertEqual(
            alerts._post_entry_tf_extremes(
                data,
                current_price=100.0,
                opened_at=150.0,
                recover_missed=True,
                now=400.0,
            ),
            (111.0, 99.0),
        )

    def test_stale_ohlcv_is_reduced_to_spot_only_for_exit_detection(self):
        data = SimpleNamespace(
            highs=[120.0],
            lows=[80.0],
            timestamps=[900.0],
            fetched_at=100.0,
            is_simulated=False,
            candle_source="spot_normalized_futures",
        )

        self.assertEqual(
            alerts._post_entry_tf_extremes(
                data,
                current_price=100.0,
                opened_at=0.0,
                timeframe="M15",
                now=2000.0,
            ),
            (100.0, 100.0),
        )

    def test_signal_lock_is_removed_without_an_active_persisted_trade(self):
        active_signal = {"M15": "BUY", "H1": "SELL"}
        last_fired = {"M15": 100.0, "H1": 200.0}
        pending = {"H1": "SELL"}

        alerts._reconcile_signal_locks(
            active_signal,
            last_fired,
            pending,
            [{"timeframe": "H1", "status": "open"}],
        )

        self.assertEqual(active_signal, {"H1": "SELL"})
        self.assertEqual(last_fired, {"H1": 200.0})
        self.assertEqual(pending, {"H1": "SELL"})

    def test_tp3_starts_ten_minute_reanalysis_cooldown(self):
        state = alerts.AccountAlertState(active_signal={"H1": "SELL"})

        with patch.object(alerts.time, "time", return_value=1000.0):
            deadline = alerts.clear_signal_lock(
                "H1",
                after_tp=True,
                state=state,
            )

        self.assertEqual(deadline, 1600.0)
        self.assertEqual(state.tp_cooldown_until["H1"], 1600.0)
        self.assertEqual(state.closed_signal["H1"], "SELL")

        with patch.object(alerts.time, "time", return_value=1001.0):
            self.assertFalse(
                alerts._should_send("H1", "SELL", state=state)
            )

        # The same direction is re-armed only after the full ten-minute
        # analysis window has elapsed.
        with patch.object(alerts.time, "time", return_value=1601.0):
            self.assertTrue(
                alerts._should_send("H1", "SELL", state=state)
            )
        self.assertNotIn("H1", state.tp_cooldown_until)

    def test_legacy_tp3_lock_rearms_after_cooldown(self):
        state = alerts.AccountAlertState(
            closed_signal={"M15": "BUY"},
        )
        legacy_tp3 = {
            "direction": "BUY",
            "timeframe": "M15",
            "status": "tp3_hit",
            "closed_at": 1000.0,
        }

        with patch.object(
            alerts.trade_tracker,
            "get_all_trades",
            return_value=[legacy_tp3],
        ), patch.object(alerts.time, "time", return_value=1700.0):
            self.assertTrue(
                alerts._should_send("M15", "BUY", state=state)
            )

        self.assertNotIn("M15", state.closed_signal)

    async def test_tp_reanalysis_start_and_completion_retry_before_rearming(self):
        bot = AsyncMock()
        state = alerts.AccountAlertState(
            active_signal={"scalp:M15": "BUY"},
            closed_signal={"scalp:M15": "BUY"},
            forming_alert_sent={"scalp:M15": "BUY"},
            momentum_shift_warned={"scalp:M15": "SELL"},
            tp_cooldown_until={"scalp:M15": 1600.0},
            tp_reanalysis_until={"scalp:M15": 1600.0},
            tp_reanalysis_start_sent={"scalp:M15": False},
        )
        subs = {123}

        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(return_value=(set(), False)),
        ) as broadcast, patch.object(alerts.time, "time", return_value=1001.0):
            self.assertFalse(
                await alerts._advance_tp_reanalysis(
                    bot, subs, "scalp:M15", "M15", "SCALP", state=state
                )
            )

        # A failed start notice leaves the lifecycle retryable and still blocks
        # the old signal from re-entering.
        self.assertFalse(state.tp_reanalysis_start_sent["scalp:M15"])
        with patch.object(alerts.trade_tracker, "get_all_trades", return_value=[]), patch.object(
            alerts.time, "time", return_value=1001.0
        ):
            self.assertFalse(
                alerts._should_send("scalp:M15", "BUY", state=state)
            )

        broadcast.return_value = (set(), True)
        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts, "_broadcast_text", new=broadcast
        ), patch.object(alerts.time, "time", return_value=1002.0):
            self.assertFalse(
                await alerts._advance_tp_reanalysis(
                    bot, subs, "scalp:M15", "M15", "SCALP", state=state
                )
            )
            self.assertTrue(state.tp_reanalysis_start_sent["scalp:M15"])

        # Completion is also retry-safe: a failed completion cannot re-arm the
        # stale setup or permit an entry.
        broadcast.return_value = (set(), False)
        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts, "_broadcast_text", new=broadcast
        ), patch.object(alerts.time, "time", return_value=1601.0):
            self.assertFalse(
                await alerts._advance_tp_reanalysis(
                    bot, subs, "scalp:M15", "M15", "SCALP", state=state
                )
            )
        self.assertIn("scalp:M15", state.tp_reanalysis_until)
        self.assertIn("scalp:M15", state.active_signal)

        broadcast.return_value = (set(), True)
        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts, "_broadcast_text", new=broadcast
        ), patch.object(alerts.time, "time", return_value=1601.0):
            self.assertTrue(
                await alerts._advance_tp_reanalysis(
                    bot, subs, "scalp:M15", "M15", "SCALP", state=state
                )
            )

        for mapping in (
            state.active_signal,
            state.closed_signal,
            state.forming_alert_sent,
            state.momentum_shift_warned,
            state.tp_cooldown_until,
            state.tp_reanalysis_until,
        ):
            self.assertNotIn("scalp:M15", mapping)
        self.assertIn("ALL TP HIT", broadcast.await_args_list[0].args[2])
        self.assertIn("REANALYSIS COMPLETE", broadcast.await_args_list[-1].args[2])

    async def test_combined_tp_reanalysis_is_independent_per_stream(self):
        bot = AsyncMock()
        state = alerts.AccountAlertState(
            tp_reanalysis_until={
                "scalp:M15": 1600.0,
                "interval:H1": 1600.0,
            },
            tp_reanalysis_start_sent={
                "scalp:M15": True,
                "interval:H1": True,
            },
            active_signal={
                "scalp:M15": "BUY",
                "interval:H1": "SELL",
            },
        )

        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(return_value=(set(), True)),
        ), patch.object(alerts.time, "time", return_value=1601.0):
            self.assertTrue(
                await alerts._advance_tp_reanalysis(
                    bot, {123}, "scalp:M15", "M15", "SCALP", state=state
                )
            )

        self.assertNotIn("scalp:M15", state.tp_reanalysis_until)
        self.assertIn("interval:H1", state.tp_reanalysis_until)
        self.assertIn("interval:H1", state.active_signal)

        with patch.object(alerts, "_save_signal_state"), patch.object(
            alerts, "_broadcast_text", new=AsyncMock(return_value=(set(), True))
        ), patch.object(alerts.time, "time", return_value=1601.0):
            self.assertTrue(
                await alerts._advance_tp_reanalysis(
                    bot, {123}, "interval:H1", "H1", "INTRA-HOUR", state=state
                )
            )

    def test_persisted_sl_cooldown_is_restored_before_lock_reconciliation(self):
        state = alerts.AccountAlertState(
            active_signal={"H1": "BUY"},
        )
        stopped_trade = {
            "direction": "BUY",
            "timeframe": "H1",
            "status": "sl_hit",
            "cooldown_until": 2000.0,
        }

        with patch.object(alerts.time, "time", return_value=1500.0):
            alerts._reconcile_terminal_cooldowns(
                state.sl_cooldown_until,
                [stopped_trade],
            )

        self.assertEqual(state.sl_cooldown_until["H1"], 2000.0)
        with patch.object(alerts.time, "time", return_value=1500.0):
            self.assertFalse(
                alerts._should_send("H1", "BUY", state=state)
            )

    async def test_sl_result_is_blocked_while_persisted_trade_is_active(self):
        bot = AsyncMock()
        active_trade = {
            "id": "active-sl",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "open",
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=active_trade,
        ), patch.object(
            alerts,
            "_send_result_image",
            new=AsyncMock(),
        ) as send_result:
            delivered = await alerts._send_verified_result_event(
                bot,
                {123},
                active_trade,
                "SL",
                90.0,
            )

        self.assertFalse(delivered)
        send_result.assert_not_awaited()
        bot.send_photo.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_confirmed_sl_sends_cooldown_status_with_remaining_time(self):
        bot = AsyncMock()
        closed_trade = {
            "id": "closed-sl-cooldown",
            "direction": "SELL",
            "entry": 4441.53,
            "sl": 4458.10,
            "tp1": 4416.68,
            "tp2": 4400.11,
            "timeframe": "M15",
            "status": "sl_hit",
            "closed_at": 900.0,
            "close_reason": "stop_loss",
            "cooldown_notification_pending": True,
            "cooldown_until": 2800.0,
            "cooldown_duration_seconds": 1800.0,
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=closed_trade,
        ), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(return_value=(set(), True)),
        ) as broadcast, patch.object(
            alerts.trade_tracker,
            "mark_cooldown_notification_sent",
            return_value=True,
        ) as mark_sent, patch.object(
            alerts.time,
            "time",
            return_value=1000.0,
        ):
            delivered = await alerts._send_sl_cooldown_notification(
                bot, {123}, closed_trade, "SL"
            )

        self.assertTrue(delivered)
        text = broadcast.await_args.args[2]
        self.assertIn("STOP LOSS TRIGGERED", text)
        self.assertIn("Cooldown    : ACTIVE for 30 min (2 M15 candles)", text)
        self.assertIn("Remaining   : about 30 min remaining", text)
        self.assertIn("No new M15 entries will open during cooldown.", text)
        mark_sent.assert_called_once_with("closed-sl-cooldown")

    async def test_cooldown_status_is_blocked_while_trade_is_active(self):
        bot = AsyncMock()
        active_trade = {
            "id": "active-cooldown",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "open",
            "cooldown_notification_pending": True,
            "cooldown_until": 2800.0,
            "cooldown_duration_seconds": 1800.0,
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=active_trade,
        ), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(),
        ) as broadcast:
            delivered = await alerts._send_sl_cooldown_notification(
                bot, {123}, active_trade, "SL"
            )

        self.assertFalse(delivered)
        broadcast.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()

    async def test_terminal_sl_result_is_sent_once_only(self):
        bot = AsyncMock()
        closed_trade = {
            "id": "closed-sl",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "sl_hit",
            "result_notification_pending": True,
            "closed_at": 200.0,
            "close_reason": "stop_loss",
        }
        already_sent = {
            **closed_trade,
            "result_notification_pending": False,
            "result_notification_sent_at": 123.0,
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            side_effect=[closed_trade, already_sent],
        ), patch.object(
            alerts,
            "_send_result_image",
            new=AsyncMock(return_value=True),
        ) as send_result, patch.object(
            alerts.trade_tracker,
            "mark_result_notification_sent",
            return_value=True,
        ) as mark_sent:
            first = await alerts._send_verified_result_event(
                bot, {123}, closed_trade, "SL", 90.0
            )
            second = await alerts._send_verified_result_event(
                bot, {123}, closed_trade, "SL", 90.0
            )

        self.assertTrue(first)
        self.assertFalse(second)
        send_result.assert_awaited_once()
        mark_sent.assert_called_once_with("closed-sl")

    async def test_tp1_original_stop_result_is_not_mislabeled_break_even(self):
        bot = AsyncMock()
        closed_trade = {
            "id": "tp1-original-sl",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "tp1_sl_hit",
            "closed_at": 200.0,
            "close_reason": "stop_loss",
            "tp1_hit": True,
        }

        with patch.object(
            alerts,
            "generate_result_image",
            return_value=b"image",
        ):
            sent = await alerts._send_result_image(
                bot, {123}, closed_trade, "TP1_SL", 90.0
            )

        self.assertTrue(sent)
        caption = bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("ORIGINAL STOP LOSS HIT AFTER TP1", caption)
        self.assertNotIn("BREAK-EVEN EXIT", caption)
        self.assertIn("no broker order or fill is connected or confirmed", caption)
        self.assertIn("not realized P&L", caption)

    async def test_status_only_sl_record_is_not_notified(self):
        bot = AsyncMock()
        stale_trade = {
            "id": "stale-sl",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "sl_hit",
            "result_notification_pending": True,
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=stale_trade,
        ), patch.object(
            alerts,
            "_send_result_image",
            new=AsyncMock(),
        ) as send_result:
            delivered = await alerts._send_verified_result_event(
                bot, {123}, stale_trade, "SL", 90.0
            )

        self.assertFalse(delivered)
        send_result.assert_not_awaited()
        bot.send_photo.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_low_level_sl_sender_also_rejects_active_trade(self):
        bot = AsyncMock()
        active_trade = {
            "id": "active-low-level-sl",
            "direction": "BUY",
            "entry": 100.0,
            "sl": 90.0,
            "tp1": 110.0,
            "tp2": 120.0,
            "timeframe": "M15",
            "status": "open",
        }

        delivered = await alerts._send_result_image(
            bot, {123}, active_trade, "SL", 90.0
        )

        self.assertFalse(delivered)
        bot.send_photo.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_entry_and_invalidation_events_are_rejected_as_result_cards(self):
        bot = AsyncMock()
        for event, status in (("ENTRY", "open"), ("INVALIDATED", "invalidated")):
            trade = {
                "id": f"lifecycle-{event.lower()}",
                "direction": "BUY",
                "entry": 100.0,
                "sl": 90.0,
                "tp1": 110.0,
                "tp2": 120.0,
                "timeframe": "M15",
                "status": status,
            }
            with patch.object(
                alerts.trade_tracker,
                "get_trade_by_id",
                return_value=trade,
            ), patch.object(
                alerts,
                "_send_result_image",
                new=AsyncMock(),
            ) as send_result:
                delivered = await alerts._send_verified_result_event(
                    bot, {123}, trade, event, 100.0, 123
                )

            self.assertFalse(delivered)
            send_result.assert_not_awaited()

        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()

    async def test_entry_lifecycle_notice_is_not_a_tp_result(self):
        bot = AsyncMock()
        trade = {
            "id": "entry-lifecycle",
            "account_id": 123,
            "direction": "BUY",
            "entry": 100.0,
            "entry_touch_quote": 99.9,
            "entry_level_touched_at": 1000.0,
            "timeframe": "M15",
            "status": "open",
            "lifecycle_notification_pending": True,
            "lifecycle_notification_event": "ENTRY",
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=trade,
        ), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(return_value=(set(), True)),
        ) as broadcast, patch.object(
            alerts.trade_tracker,
            "mark_lifecycle_notification_sent",
            return_value=True,
        ) as mark_sent:
            delivered = await alerts._send_lifecycle_notification(
                bot, {123}, trade, "ENTRY", 123
            )

        self.assertTrue(delivered)
        text = broadcast.await_args.args[2]
        self.assertIn("ENTRY LEVEL TOUCHED", text)
        self.assertIn("Broker fill: NOT CONFIRMED", text)
        self.assertNotIn("TP1 HIT", text)
        mark_sent.assert_called_once_with("entry-lifecycle", "ENTRY", 123)

    async def test_invalidation_lifecycle_notice_stays_pending_when_delivery_fails(self):
        bot = AsyncMock()
        trade = {
            "id": "invalidated-lifecycle",
            "direction": "SELL",
            "entry": 100.0,
            "timeframe": "M15",
            "status": "invalidated",
            "close_reason": "pre_entry_invalidation",
            "invalidation_evidence": {
                "quote": 101.2,
                "invalidation_level": 101.0,
            },
            "lifecycle_notification_pending": True,
            "lifecycle_notification_event": "INVALIDATED",
        }

        with patch.object(
            alerts.trade_tracker,
            "get_trade_by_id",
            return_value=trade,
        ), patch.object(
            alerts,
            "_broadcast_text",
            new=AsyncMock(return_value=(set(), False)),
        ) as broadcast, patch.object(
            alerts.trade_tracker,
            "mark_lifecycle_notification_sent",
        ) as mark_sent:
            delivered = await alerts._send_lifecycle_notification(
                bot, {123}, trade, "INVALIDATED", 123
            )

        self.assertFalse(delivered)
        text = broadcast.await_args.args[2]
        self.assertIn("PENDING ENTRY INVALIDATED", text)
        self.assertIn("Observed quote: 101.20", text)
        self.assertIn("Invalidation: 101.00", text)
        self.assertNotIn("TP1 HIT", text)
        mark_sent.assert_not_called()

    def _analysis(self):
        return SimpleNamespace(
            kill_zone="",
            is_kill_zone=False,
            buy_votes=4,
            sell_votes=2,
            price=2350.0,
            adx=25.0,
            confidence=78,
            htf_bias="Bullish",
            early_entry=2348.5,
            limit_entry=0.0,
            ote_high=2352.0,
            ote_low=2344.0,
            price_source="spot",
            candle_source="spot_normalized_futures",
        )

    async def test_setup_forming_alert_is_deduplicated_after_delivery(self):
        bot = AsyncMock()

        await alerts._send_setup_forming_alert(
            bot, {123}, self._analysis(), "M15", "BUY"
        )
        await alerts._send_setup_forming_alert(
            bot, {123}, self._analysis(), "M15", "BUY"
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("SETUP FORMING", bot.send_message.await_args.kwargs["text"])
        self.assertIn("4/8 core indicators", bot.send_message.await_args.kwargs["text"])
        self.assertIn("Watch limit : 2,348.50", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(alerts._forming_alert_sent["M15"], "BUY")

    async def test_setup_forming_alert_retries_after_delivery_failure(self):
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("temporary Telegram error"), None]

        await alerts._send_setup_forming_alert(
            bot, {123}, self._analysis(), "M15", "BUY"
        )
        self.assertNotIn("M15", alerts._forming_alert_sent)

        await alerts._send_setup_forming_alert(
            bot, {123}, self._analysis(), "M15", "BUY"
        )

        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(alerts._forming_alert_sent["M15"], "BUY")

    async def test_momentum_shift_warns_once_after_delivery(self):
        bot = AsyncMock()
        trade = {"direction": "BUY", "entry": 2350.0, "sl": 2335.0}

        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "SELL"
        )
        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "SELL"
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("MOMENTUM SHIFT", bot.send_message.await_args.kwargs["text"])
        self.assertIn("New bias    : SELL forming", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(alerts._momentum_shift_warned["M15"], "SELL")

    async def test_momentum_shift_retries_after_delivery_failure(self):
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("temporary Telegram error"), None]
        trade = {"direction": "BUY", "entry": 2350.0, "sl": 2335.0}

        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "SELL"
        )
        self.assertNotIn("M15", alerts._momentum_shift_warned)

        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "SELL"
        )

        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(alerts._momentum_shift_warned["M15"], "SELL")

    async def test_new_momentum_shift_deletes_previous_card_before_sending(self):
        events = []
        bot = AsyncMock()
        message_ids = iter((101, 202))

        async def send_message(**kwargs):
            message_id = next(message_ids)
            events.append(("send", message_id))
            return SimpleNamespace(message_id=message_id)

        async def delete_message(**kwargs):
            events.append(("delete", kwargs["message_id"]))

        bot.send_message.side_effect = send_message
        bot.delete_message.side_effect = delete_message
        state = alerts.AccountAlertState()
        trade = {"direction": "BUY", "entry": 2350.0, "sl": 2335.0}

        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "SELL", state=state
        )
        await alerts._send_momentum_shift_warning(
            bot, {123}, trade, "M15", "BUY", state=state
        )

        self.assertEqual(events, [("send", 101), ("delete", 101), ("send", 202)])
        self.assertEqual(state.momentum_shift_message_ids, {"123": 202})

    async def test_momentum_shift_does_not_send_if_old_card_cannot_be_deleted(self):
        bot = AsyncMock()
        bot.delete_message.side_effect = RuntimeError("Telegram delete failed")
        state = alerts.AccountAlertState(
            momentum_shift_warned={"M15": "SELL"},
            momentum_shift_message_ids={"123": 101},
        )

        await alerts._send_momentum_shift_warning(
            bot,
            {123},
            {"direction": "BUY", "entry": 2350.0, "sl": 2335.0},
            "M15",
            "BUY",
            state=state,
        )

        bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=101)
        bot.send_message.assert_not_awaited()
        self.assertEqual(state.momentum_shift_warned, {"M15": "SELL"})
        self.assertEqual(state.momentum_shift_message_ids, {"123": 101})

    async def test_setup_forming_alert_is_sent_on_live_scan(self):
        from src import market_hours

        forming = SimpleNamespace(
            action="WAIT",
            setup_quality="FORMING",
            confidence=78,
            win_probability=0,
            confidence_score=60,
            rr_ratio=1.5,
            legacy_direction="BUY",
            directional_indication="NEUTRAL",
            legacy_confirmation="NEUTRAL",
            analysis_mode="scalp",
            institutional_report={
                "data_quality": "REAL_OHLCV",
                "direction": "WAIT",
                "legacy": {"direction": "BUY", "confirmation": "NEUTRAL"},
            },
            is_simulated=False,
            buy_votes=4,
            sell_votes=2,
            adx=25.0,
            price=2350.0,
            htf_bias="Bullish",
            kill_zone="",
            is_kill_zone=False,
            early_entry=2348.5,
            limit_entry=0.0,
            ote_high=2352.0,
            ote_low=2344.0,
            price_source="spot",
            candle_source="spot_normalized_futures",
        )
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_mode_config", return_value=SimpleNamespace(
                 name="scalp",
                 preferred_timeframe="M15",
                 confluence_min_tfs=3,
             )), \
             patch.object(alerts, "get_scan_timeframes", return_value=["M15"]), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=forming)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(context)

        self.assertEqual(context.application.bot.send_message.await_count, 1)
        text = context.application.bot.send_message.await_args.kwargs["text"]
        self.assertIn("PROVISIONAL EARLY ENTRY", text)
        self.assertIn("not saved as an active trade", text)

    async def test_confirmed_momentum_shift_is_reached_by_live_scan(self):
        from src import market_hours
        from src.analysis.modes import MODES

        reversal = SimpleNamespace(
            action="SELL",
            setup_quality="A",
            confidence=85,
            win_probability=70,
            buy_votes=1,
            sell_votes=7,
            adx=25.0,
            is_simulated=False,
            price_source="spot",
            candle_source="spot_normalized_futures",
            htf_bias="Neutral",
            choch="NONE",
        )
        open_trade = {
            "id": "open-buy",
            "timeframe": "M15",
            "direction": "BUY",
            "entry": 2350.0,
            "sl": 2335.0,
        }
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))
        context.application.bot.send_message.return_value = SimpleNamespace(
            message_id=501
        )
        state = alerts.AccountAlertState()
        saved_records = []

        def save_account_state(account_id, saved_state):
            saved_records.append(alerts._state_record(saved_state))

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_user_mode", return_value="scalp"), \
             patch.object(alerts, "get_user_mode_config", return_value=MODES["scalp"]), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[("SCALP", "M15", "scalp")],
             ), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=reversal)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(
                 alerts,
                 "get_cached_gold_quote",
                 return_value={
                     "price": 2350.0,
                     "source": "spot",
                     "symbol": "XAU/USD",
                     "bid": 2349.9,
                     "ask": 2350.1,
                 },
             ), \
             patch.object(alerts, "fetch_ohlcv", new=AsyncMock(return_value=None)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[open_trade]), \
             patch.object(alerts.trade_tracker, "get_all_trades", return_value=[open_trade]), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(alerts, "_save_signal_state", side_effect=save_account_state), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(
                context, account_id=123, state=state
            )

        self.assertEqual(context.application.bot.send_message.await_count, 1)
        text = context.application.bot.send_message.await_args.kwargs["text"]
        self.assertIn("MOMENTUM SHIFT", text)
        self.assertIn("New bias    : SELL confirmed", text)
        self.assertNotIn("XAU/USD  SELL", text.split("MOMENTUM SHIFT", 1)[-1])
        self.assertEqual(state.momentum_shift_message_ids, {"123": 501})
        self.assertEqual(saved_records[-1]["momentum_shift_message_ids"], {"123": 501})
        self.assertEqual(saved_records[-1]["momentum_shift_warned"], {"M15": "SELL"})

        # Scheduled scans reload state from disk. The persisted lock must stop
        # the same live reversal from sending another card on the next scan.
        reloaded_state = alerts._state_from_record(saved_records[-1])
        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_user_mode", return_value="scalp"), \
             patch.object(alerts, "get_user_mode_config", return_value=MODES["scalp"]), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[("SCALP", "M15", "scalp")],
             ), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=reversal)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(
                 alerts,
                 "get_cached_gold_quote",
                 return_value={
                     "price": 2350.0,
                     "source": "spot",
                     "symbol": "XAU/USD",
                     "bid": 2349.9,
                     "ask": 2350.1,
                 },
             ), \
             patch.object(alerts, "fetch_ohlcv", new=AsyncMock(return_value=None)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[open_trade]), \
             patch.object(alerts.trade_tracker, "get_all_trades", return_value=[open_trade]), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(alerts, "_save_signal_state", side_effect=save_account_state), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(
                context, account_id=123, state=reloaded_state
            )

        self.assertEqual(context.application.bot.send_message.await_count, 1)

    async def test_entry_alert_delivers_card_even_when_chart_is_unavailable(self):
        bot = AsyncMock()
        analysis = SimpleNamespace(
            early_entry=0.0,
            entry=2350.0,
            stop_loss=2335.0,
            tp1=2380.0,
            tp2=2400.0,
            tp3=2420.0,
            action="BUY",
            setup_quality="A",
            win_probability=78,
        )

        with patch.object(alerts, "early_entry_card", return_value="ENTRY ALERT"), \
             patch(
                 "src.chart_generator.generate_chart_image",
                 new=AsyncMock(return_value=None),
             ):
            delivered = await alerts._fire_signal(bot, {123}, analysis, "M15")

        self.assertTrue(delivered)
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertEqual(
            bot.send_message.await_args.kwargs["text"],
            "ENTRY ALERT",
        )

    async def test_combined_scan_analyzes_scalp_and_interval_profiles(self):
        from src import market_hours
        from src.analysis.modes import MODES

        waiting = SimpleNamespace(
            action="WAIT",
            setup_quality="WAIT",
            confidence=0,
            win_probability=0,
            is_simulated=False,
            buy_votes=0,
            sell_votes=0,
            adx=10.0,
        )
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))
        state = alerts.AccountAlertState()

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_user_mode", return_value="scalp_interval"), \
             patch.object(
                 alerts,
                 "get_user_mode_config",
                 return_value=MODES["scalp_interval"],
             ), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[
                     ("SCALP", "M15", "scalp"),
                    ("INTRA-HOUR", "H1", "intraday"),
                 ],
             ), \
             patch.object(alerts, "_load_account_state", return_value=state), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(
                 alerts,
                 "_safe_analyze",
                 new=AsyncMock(return_value=waiting),
             ) as safe_analyze, \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "get_all_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(alerts, "_save_signal_state"), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(context, account_id=123, state=state)

        self.assertEqual(safe_analyze.await_count, 2)
        safe_analyze.assert_any_await("M15", "scalp")
        safe_analyze.assert_any_await("H1", "intraday")

    def test_single_mode_alert_specs_keep_legacy_state_key(self):
        with patch.object(alerts, "get_user_mode", return_value="scalp"), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[("SCALP", "M15", "scalp")],
             ):
            self.assertEqual(
                alerts._alert_stream_specs(123),
                [("SCALP", "M15", "scalp", "M15")],
            )

    def test_combined_streams_can_share_timeframe_without_cross_suppression(self):
        state = alerts.AccountAlertState()
        active_scalp_trade = {
            "id": "scalp-trade",
            "timeframe": "M15",
            "status": "open",
            "direction": "BUY",
            "mode": "scalp",
            "tp3": 2420.0,
        }

        with patch.object(alerts, "get_user_mode", return_value="scalp_interval"), \
             patch.object(
                 alerts.trade_tracker,
                 "get_all_trades",
                 return_value=[active_scalp_trade],
             ):
            self.assertTrue(
                alerts._should_send(
                    "interval:M15",
                    "BUY",
                    state=state,
                    account_id=123,
                )
            )

    def test_combined_cooldowns_use_raw_timeframes_per_stream(self):
        state = alerts.AccountAlertState(
            active_signal={
                "scalp:M5": "BUY",
                "interval:H1": "SELL",
            }
        )

        with patch.object(alerts, "_save_signal_state"), \
             patch.object(alerts.time, "time", return_value=1_000.0):
            scalp_deadline = alerts.clear_signal_lock(
                "scalp:M5",
                after_sl=True,
                state=state,
                account_id=123,
            )
            interval_deadline = alerts.clear_signal_lock(
                "interval:H1",
                after_sl=True,
                state=state,
                account_id=123,
            )

        self.assertEqual(scalp_deadline, 1_000.0 + 2 * 5 * 60)
        self.assertEqual(interval_deadline, 1_000.0 + 2 * 60 * 60)
        self.assertIn("scalp:M5", state.sl_cooldown_until)
        self.assertIn("interval:H1", state.sl_cooldown_until)

    def test_combined_timeframe_change_clears_only_changed_stream_pending_state(self):
        state = alerts.AccountAlertState(
            mode="scalp_interval",
            timeframe="scalp=M15|interval=H1",
            pending_signal={
                "scalp:M15": "BUY",
                "interval:H1": "SELL",
            },
        )

        with patch.object(alerts, "get_user_mode", return_value="scalp_interval"), \
             patch.object(
                 alerts,
                 "get_combined_timeframes",
                 return_value={"scalp": "M5", "interval": "H1"},
             ), \
             patch.object(alerts, "_save_signal_state"):
            alerts._sync_mode_state(123, state)

        self.assertEqual(state.pending_signal, {"interval:H1": "SELL"})

    def test_orphaned_pending_claim_is_cleared_before_a_new_scan(self):
        state = alerts.AccountAlertState(
            pending_signal={"interval:H1": "BUY"},
        )

        with patch.object(alerts, "_save_signal_state") as save_state:
            alerts._clear_orphaned_pending_claims(
                state.pending_signal,
                account_id=8039158711,
                state=state,
            )

        self.assertEqual(state.pending_signal, {})
        save_state.assert_called_once_with(8039158711, state)

    async def test_combined_scan_delivers_both_stream_labels(self):
        from src import market_hours
        from src.analysis.modes import MODES

        def signal(tf, mode):
            return SimpleNamespace(
                action="BUY",
                setup_quality="C",
                confidence=85,
                win_probability=40,
                buy_votes=7,
                sell_votes=1,
                adx=25.0,
                is_simulated=False,
                price_source="spot",
                candle_source="spot_normalized_futures",
                htf_bias="Bullish",
                choch="NONE",
                entry=2350.0,
                stop_loss=2335.0,
                tp1=2380.0,
                tp2=2400.0,
                tp3=2420.0,
                rr_ratio=2.0,
                early_entry=0.0,
                limit_entry=0.0,
                atr=10.0,
                timeframe=tf,
                trade_type="Scalp" if mode == "scalp" else "Intraday",
                setup_status="MODERATE ENTRY",
                signal_status="MODERATE ENTRY",
            )

        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))
        state = alerts.AccountAlertState()
        delivered_labels = []
        scalp_trade = {
            "id": "scalp-trade",
            "timeframe": "M15",
            "status": "open",
            "direction": "BUY",
            "mode": "scalp",
            "opened_at": time.time(),
        }
        interval_trade = {
            "id": "interval-trade",
            "timeframe": "H1",
            "status": "open",
            "direction": "BUY",
            "mode": "intraday",
            "opened_at": time.time(),
        }
        persisted_trades = []

        async def fire_signal(_bot, _subs, _analysis, _tf, alert_label=""):
            delivered_labels.append(alert_label)
            return True

        def persist_trade(**_kwargs):
            persisted_trades.append(
                scalp_trade if len(persisted_trades) == 0 else interval_trade
            )
            return True

        def all_trades(_account_id):
            return list(persisted_trades)

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_user_mode", return_value="scalp_interval"), \
             patch.object(
                 alerts,
                 "get_user_mode_config",
                 return_value=MODES["scalp_interval"],
             ), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[
                     ("SCALP", "M15", "scalp"),
                     ("INTRA-HOUR", "H1", "intraday"),
                 ],
             ), \
             patch.object(alerts, "_load_account_state", return_value=state), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(
                 alerts,
                 "_safe_analyze",
                 new=AsyncMock(side_effect=signal),
             ), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
              patch.object(
                  alerts,
                  "get_cached_gold_quote",
                  return_value={
                      "price": 2350.0,
                      "source": "spot",
                      "symbol": "XAU/USD",
                      "bid": 2349.9,
                      "ask": 2350.1,
                  },
              ), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "get_all_trades", side_effect=all_trades), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "open_trade", side_effect=persist_trade), \
             patch.object(alerts, "_fire_signal", new=AsyncMock(side_effect=fire_signal)), \
             patch.object(alerts, "_save_signal_state"), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(context, account_id=123, state=state)

        self.assertEqual(delivered_labels, ["SCALP", "INTRA-HOUR"])

    async def test_combined_scan_keeps_setup_and_momentum_alerts_independent(self):
        from src import market_hours
        from src.analysis.modes import MODES

        scalp_forming = SimpleNamespace(
            action="WAIT",
            setup_quality="FORMING",
            confidence=78,
            win_probability=0,
            confidence_score=60,
            rr_ratio=1.5,
            legacy_direction="BUY",
            directional_indication="NEUTRAL",
            legacy_confirmation="NEUTRAL",
            analysis_mode="scalp",
            institutional_report={
                "data_quality": "REAL_OHLCV",
                "direction": "WAIT",
                "legacy": {"direction": "BUY", "confirmation": "NEUTRAL"},
            },
            is_simulated=False,
            price_source="spot",
            candle_source="spot_normalized_futures",
            buy_votes=4,
            sell_votes=1,
            adx=25.0,
            price=2350.0,
            htf_bias="Bullish",
            kill_zone="",
            is_kill_zone=False,
            early_entry=2348.5,
            limit_entry=0.0,
            ote_high=2352.0,
            ote_low=2344.0,
        )
        interval_reversal = SimpleNamespace(
            action="SELL",
            setup_quality="A",
            confidence=85,
            win_probability=70,
            is_simulated=False,
            price_source="spot",
            candle_source="spot_normalized_futures",
            buy_votes=1,
            sell_votes=7,
            adx=25.0,
            htf_bias="Neutral",
            choch="NONE",
        )
        interval_trade = {
            "id": "interval-buy",
            "timeframe": "H1",
            "direction": "BUY",
            "entry": 2350.0,
            "sl": 2335.0,
            "status": "open",
            "mode": "intraday",
        }
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))
        state = alerts.AccountAlertState()

        async def analyze_stream(tf, mode):
            return scalp_forming if mode == "scalp" else interval_reversal

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_user_mode", return_value="scalp_interval"), \
             patch.object(
                 alerts,
                 "get_user_mode_config",
                 return_value=MODES["scalp_interval"],
             ), \
             patch.object(
                 alerts,
                 "get_monitoring_streams",
                 return_value=[
                     ("SCALP", "M15", "scalp"),
                     ("INTRA-HOUR", "H1", "intraday"),
                 ],
             ), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(side_effect=analyze_stream)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(alerts, "fetch_ohlcv", new=AsyncMock(return_value=None)), \
             patch.object(
                 alerts.trade_tracker,
                 "get_active_trades",
                 return_value=[interval_trade],
             ), \
             patch.object(
                 alerts.trade_tracker,
                 "get_all_trades",
                 return_value=[interval_trade],
             ), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ), \
             patch.object(alerts, "_save_signal_state"):
            await alerts._check_and_alert_once(context, account_id=123, state=state)

        texts = [
            call.kwargs["text"]
            for call in context.application.bot.send_message.await_args_list
        ]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("PROVISIONAL EARLY ENTRY" in text and "SCALP  XAU/USD  M15" in text for text in texts))
        self.assertTrue(any("MOMENTUM SHIFT" in text and "INTRA-HOUR  XAU/USD  H1" in text for text in texts))
        self.assertEqual(state.forming_alert_sent, {"scalp:M15": "BUY"})
        self.assertEqual(state.momentum_shift_warned, {"interval:H1": "SELL"})

    async def test_combined_missed_entry_alerts_keep_trade_stream_labels(self):
        bot = AsyncMock()
        context = SimpleNamespace(bot=bot)
        state = alerts.AccountAlertState()
        now = time.time()
        trades = [
            {
                "id": "scalp-missed",
                "mode": "scalp",
                "timeframe": "M15",
                "direction": "BUY",
                "entry": 100.0,
                "sl": 90.0,
                "tp1": 110.0,
                "tp2": 120.0,
                "tp3": 130.0,
                "confidence": 80,
                "opened_at": now - 20 * 60,
                "status": "open",
            },
            {
                "id": "interval-missed",
                "mode": "intraday",
                "timeframe": "H1",
                "direction": "SELL",
                "entry": 100.0,
                "sl": 110.0,
                "tp1": 90.0,
                "tp2": 80.0,
                "tp3": 70.0,
                "confidence": 80,
                "opened_at": now - 70 * 60,
                "status": "open",
            },
        ]

        with patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=100.0)), \
             patch.object(
                 alerts.trade_tracker,
                 "get_active_trades",
                 return_value=trades,
             ), \
             patch.object(alerts, "_save_signal_state"), \
             patch(
                 "src.market_hours.market_status",
                 return_value={"is_open": True},
             ):
            await alerts._send_trade_reminder_once(
                context, account_id=123, state=state
            )

        self.assertEqual(bot.send_message.await_count, 2)
        sent_texts = [
            call.kwargs["text"]
            for call in bot.send_message.await_args_list
        ]
        self.assertTrue(any("SCALP ALERT" in text and "MISSED ALERT" in text for text in sent_texts))
        self.assertTrue(any("INTRA-HOUR ALERT" in text and "MISSED ALERT" in text for text in sent_texts))

    def test_combined_entry_cards_use_exact_strategy_headings(self):
        from src.utils.formatting import early_entry_card

        analysis = SimpleNamespace(
            timeframe="M15",
            session="",
            action="BUY",
            trade_type="Scalp",
            setup_quality="A",
            win_probability=80,
            htf_bias="Neutral",
            entry=100.0,
            stop_loss=90.0,
            tp1=110.0,
            tp2=120.0,
            tp3=130.0,
            atr=10.0,
            early_entry=0.0,
            fib_382=0.0,
            fib_500=0.0,
            fib_618=0.0,
            confluence_list=[],
            candle_pattern="None",
            kill_zone="",
            is_kill_zone=False,
            pdh=0.0,
            pdl=0.0,
            premium_discount="",
            daily_bias="",
            near_round="",
            wait_reason="",
            rr_ratio=0.0,
        )

        scalp_card = early_entry_card(analysis, alert_label="SCALP")
        interval_card = early_entry_card(analysis, alert_label="INTRA-HOUR")

        self.assertTrue(scalp_card.startswith("<pre>\n⚡ SCALP ENTRY"))
        self.assertTrue(interval_card.startswith("<pre>\n📊 INTRA-HOUR ENTRY"))
        self.assertIn("Entry status", scalp_card)
        self.assertIn("Entry status", interval_card)
        self.assertIn("TP1 1:1.00 | TP2 1:2.00 |", scalp_card)
        self.assertIn("TP3 1:3.00", scalp_card)
        self.assertIn("Price distance", scalp_card)
        self.assertIn("SL 10.00 (1.00 ATR)", scalp_card)
        self.assertRegex(scalp_card, r"TP1\s+10\.00\s+\(1\.00 ATR\)")
        self.assertIn("Spread-adjusted R:R: Unavailable", " ".join(scalp_card.split()))
        self.assertIn("two-sided quote", scalp_card)

    async def test_entry_alert_can_identify_its_stream(self):
        bot = AsyncMock()
        analysis = SimpleNamespace(
            early_entry=0.0,
            entry=2350.0,
            stop_loss=2335.0,
            tp1=2380.0,
            tp2=2400.0,
            tp3=2420.0,
            action="BUY",
            setup_quality="A",
            win_probability=78,
        )

        with patch.object(
            alerts,
            "early_entry_card",
            side_effect=lambda _analysis, alert_label="": f"{alert_label} ALERT",
        ), \
             patch(
                 "src.chart_generator.generate_chart_image",
                 new=AsyncMock(return_value=None),
             ):
            delivered = await alerts._fire_signal(
                bot, {123}, analysis, "M15", alert_label="SCALP"
            )

        self.assertTrue(delivered)
        self.assertEqual(
            bot.send_message.await_args.kwargs["text"],
            "SCALP ALERT",
        )

    async def test_entry_alert_is_withheld_when_trade_cannot_be_persisted(self):
        from src import market_hours

        full_signal = SimpleNamespace(
            action="BUY",
            setup_quality="A",
            confidence=85,
            win_probability=75,
            buy_votes=7,
            sell_votes=1,
            adx=25.0,
            is_simulated=False,
            price_source="spot",
            candle_source="spot_normalized_futures",
            htf_bias="Bullish",
            choch="NONE",
            entry=2350.0,
            stop_loss=2335.0,
            tp1=2380.0,
            tp2=2400.0,
            tp3=2420.0,
            rr_ratio=2.0,
            early_entry=0.0,
            limit_entry=0.0,
            atr=10.0,
        )
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_mode_config", return_value=SimpleNamespace(
                 name="intraday",
                 confluence_min_tfs=3,
                 alert_min_win_probability=60,
                 alert_min_grades=("A+", "A"),
             )), \
             patch.object(alerts, "get_scan_timeframes", return_value=["M15"]), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=full_signal)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
              patch.object(
                  alerts,
                  "get_cached_gold_quote",
                  return_value={
                      "price": 2350.0,
                      "source": "spot",
                      "symbol": "XAU/USD",
                      "bid": 2349.9,
                      "ask": 2350.1,
                  },
              ), \
             patch.object(alerts, "fetch_ohlcv", new=AsyncMock(return_value=None)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "get_all_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(alerts.trade_tracker, "open_trade", return_value=False) as open_trade, \
             patch.object(alerts, "_fire_signal", new=AsyncMock()) as fire_signal, \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ):
            await alerts._check_and_alert_once(context)

        open_trade.assert_called_once()
        fire_signal.assert_not_awaited()
        context.application.bot.send_message.assert_not_awaited()

    async def test_simulated_setup_does_not_send_any_notification(self):
        from src import market_hours

        simulated = SimpleNamespace(
            action="WAIT",
            setup_quality="FORMING",
            confidence=0,
            win_probability=0,
            is_simulated=True,
            buy_votes=4,
            sell_votes=1,
            adx=25.0,
        )
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_mode_config", return_value=SimpleNamespace(
                 confluence_min_tfs=3,
             )), \
             patch.object(alerts, "get_scan_timeframes", return_value=["M15"]), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=simulated)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(alerts.trade_tracker, "get_active_trades", return_value=[]), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ), \
             patch.object(alerts, "_send_setup_forming_alert", new=AsyncMock()) as setup_alert:
            await alerts._check_and_alert_once(context)

        setup_alert.assert_not_awaited()

    async def test_simulated_full_signal_does_not_send_momentum_warning(self):
        from src import market_hours

        simulated = SimpleNamespace(
            action="SELL",
            setup_quality="A",
            confidence=85,
            win_probability=70,
            buy_votes=0,
            sell_votes=8,
            adx=25.0,
            is_simulated=True,
        )
        open_trade = {
            "timeframe": "M15",
            "direction": "BUY",
            "entry": 2350.0,
            "sl": 2335.0,
        }
        context = SimpleNamespace(application=SimpleNamespace(bot=AsyncMock()))

        with patch.object(alerts, "_sync_mode_state"), \
             patch.object(alerts, "get_mode_config", return_value=SimpleNamespace(
                 confluence_min_tfs=3,
             )), \
             patch.object(alerts, "get_scan_timeframes", return_value=["M15"]), \
             patch.object(alerts, "_load", return_value={123}), \
             patch.object(alerts, "_safe_analyze", new=AsyncMock(return_value=simulated)), \
             patch.object(alerts, "get_gold_price", new=AsyncMock(return_value=2350.0)), \
             patch.object(alerts, "fetch_ohlcv", new=AsyncMock(return_value=None)), \
             patch.object(
                 alerts.trade_tracker,
                 "get_active_trades",
                 return_value=[open_trade],
             ), \
             patch.object(alerts.trade_tracker, "check_trades", return_value=[]), \
             patch.object(
                 market_hours,
                 "market_status",
                 return_value={
                     "is_open": True,
                     "status_text": "MARKET OPEN",
                     "note": "Test session",
                 },
             ), \
             patch.object(alerts, "_should_send") as should_send, \
             patch.object(
                 alerts,
                 "_send_momentum_shift_warning",
                 new=AsyncMock(),
             ) as shift_warning:
            await alerts._check_and_alert_once(context)

        should_send.assert_not_called()
        shift_warning.assert_not_awaited()