"""Regression tests for market-data alignment and analysis evidence."""
import os
import sys
import time
import math
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.analysis import engine
from src.analysis import market_data
from src.analysis.modes import MODES, resolve_momentum_pullback_profile
from src.analysis.engine import MarketAnalysis
from src.handlers import callbacks
from src.utils import formatting


class AnalysisIntegrityTests(unittest.TestCase):
    @staticmethod
    def _legacy_entry_test_mode():
        """Keep entry-pattern tests independent from the active wider risk floor."""
        mode = MODES["intraday"]
        return replace(
            mode,
            momentum_pullback=replace(
                mode.momentum_pullback,
                minimum_stop_distance_atr=0.25,
            ),
        )

    def test_ema_and_rsi_alignment_without_swings_cannot_create_a_trade(self):
        closes = [100.0 + index * 0.1 for index in range(24)]
        opens = [close - 0.02 for close in closes]
        highs = [close + 0.05 for close in closes]
        lows = [close - 0.05 for close in closes]

        with patch.object(engine, "_local_swings", return_value=([], [])):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, closes[-1],
                ema20=closes[-1] - 0.1,
                ema50=closes[-1] - 0.2,
                atr=1.0,
                rsi=60.0,
                previous_rsi=58.0,
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertEqual(result["direction"], "NEUTRAL")
        self.assertEqual(result["tp1"], 0.0)

    @staticmethod
    def _bullish_pullback_candles():
        size = 40
        closes = [109.8] * size
        opens = [109.7] * size
        highs = [110.0] * size
        lows = [109.5] * size
        highs[32], lows[32] = 112.55, 109.0
        opens[32], closes[32] = 110.4, 111.2
        lows[31] = 105.0
        opens[35], closes[35] = 110.7, 110.5
        opens[36], closes[36] = 110.4, 110.2
        highs[36], lows[36] = 110.3, 109.85
        opens[37], closes[37] = 109.95, 110.05
        highs[37], lows[37] = 110.2, 109.68
        opens[38], closes[38] = 110.1, 110.0
        highs[38], lows[38] = 110.25, 109.8
        opens[39], closes[39] = 110.0, 110.4
        highs[39], lows[39] = 110.6, 109.9
        return opens, highs, lows, closes

    def test_momentum_pullback_uses_structure_and_never_invents_targets(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes,
                price=110.35,
                ema20=110.0,
                ema50=111.5,  # EMA50 opposition must not veto local structure.
                atr=2.5,
                rsi=55.0,
                previous_rsi=54.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["direction"], "BUY")
        profile = resolve_momentum_pullback_profile(
            self._legacy_entry_test_mode(), "M15"
        )
        raw_expected_stop = min(
            min(lows[36:39]) - 2.5 * profile.stop_buffer_atr,
            110.35 - 2.5 * profile.minimum_stop_distance_atr,
        )
        expected_stop = math.floor(
            raw_expected_stop * 100 + 1e-9
        ) / 100
        self.assertEqual(result["stop_loss"], expected_stop)
        self.assertGreater(result["tp1"], 110.4)
        self.assertEqual(result["tp2"], 0.0)
        self.assertEqual(result["tp3"], 0.0)
        self.assertGreaterEqual(result["rr"], 1.0)

    def test_legacy_structural_targets_round_inside_buffered_pivots(self):
        buy_tp1, _, _, buy_issue = engine._structure_targets(
            "BUY",
            100.0,
            99.0,
            1.0,
            [(10, 102.005)],
            [(12, 98.0)],
            target_buffer_atr=0.10,
            minimum_rr=1.0,
            minimum_room_atr=0.75,
        )
        sell_tp1, _, _, sell_issue = engine._structure_targets(
            "SELL",
            100.0,
            101.0,
            1.0,
            [(10, 102.0)],
            [(12, 97.895)],
            target_buffer_atr=0.10,
            minimum_rr=1.0,
            minimum_room_atr=0.75,
        )

        self.assertEqual(buy_issue, "")
        self.assertEqual(sell_issue, "")
        self.assertEqual(buy_tp1, 101.90)
        self.assertLessEqual(buy_tp1, 102.005 - 0.10)
        self.assertEqual(sell_tp1, 98.00)
        self.assertGreaterEqual(sell_tp1, 97.895 + 0.10)

    def test_reference_spread_filter_rejects_spread_above_mode_atr_cap(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes,
                price=110.35,
                ema20=110.0,
                ema50=111.5,
                atr=2.5,
                rsi=55.0,
                previous_rsi=54.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
                market_spread=0.46,
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertEqual(result["direction"], "BUY")
        self.assertEqual(result["spread_filter_status"], "rejected")
        self.assertEqual(result["skip_reason"], "Spread exceeds mode limit")
        self.assertGreater(
            result["spread_atr"],
            resolve_momentum_pullback_profile(
                self._legacy_entry_test_mode(), "M15"
            ).maximum_spread_atr,
        )

    def test_reference_spread_is_costed_against_minimum_reward_risk(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes,
                price=110.35,
                ema20=110.0,
                ema50=111.5,
                atr=2.5,
                rsi=55.0,
                previous_rsi=54.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
                market_spread=0.05,
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["spread_filter_status"], "passed")
        self.assertGreaterEqual(
            result["reference_spread_rr"],
            resolve_momentum_pullback_profile(
                self._legacy_entry_test_mode(), "M15"
            ).minimum_target_rr,
        )

    def test_reference_spread_floor_is_checked_before_rounding_for_display(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )
        mode = self._legacy_entry_test_mode()
        entry = 110.35
        profile = resolve_momentum_pullback_profile(mode, "M15")

        with patch.object(engine, "_local_swings", return_value=swings):
            baseline = engine._momentum_pullback_decision(
                opens, highs, lows, closes,
                price=entry,
                ema20=110.0,
                ema50=111.5,
                atr=2.5,
                rsi=55.0,
                previous_rsi=54.0,
                mode_cfg=mode,
                timeframe="M15",
            )

        risk = abs(entry - baseline["stop_loss"])
        reward = abs(baseline["tp1"] - entry)
        exact_ratio = profile.minimum_target_rr - 0.001
        spread = (reward - exact_ratio * risk) / (1 + exact_ratio / 2)
        self.assertLess(spread / 2.5, profile.maximum_spread_atr)

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes,
                price=entry,
                ema20=110.0,
                ema50=111.5,
                atr=2.5,
                rsi=55.0,
                previous_rsi=54.0,
                mode_cfg=mode,
                timeframe="M15",
                market_spread=spread,
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertEqual(
            result["skip_reason"], "Spread-adjusted R:R below minimum"
        )
        self.assertIn(f"exact 1:{exact_ratio:.4f}", result["confirmation"])

    def test_direction_and_location_allow_early_pullback_without_minor_break(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        closes[-1] = 110.25
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.25, 110.0, 111.5,
                2.5, 55.0, 54.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["direction"], "BUY")
        self.assertEqual(result["quality_grade"], "A")
        self.assertIn("rejection confirmed", result["confirmation"])
        self.assertGreater(result["tp1"], result["entry_high"])

    def test_direction_and_location_allow_early_pullback_without_trigger(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        lows[37] = 109.9
        lows[38] = 109.9
        closes[-1] = 110.25
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.25, 110.0, 111.5,
                2.5, 55.0, 54.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["quality_grade"], "B")
        self.assertIn("two-factor entry is early", result["confirmation"])
        self.assertGreaterEqual(result["rr"], 1.5)

    def test_contained_structural_breakout_can_enter_without_waiting_for_retest(self):
        size = 40
        opens = [100.0] * size
        highs = [100.2] * size
        lows = [99.8] * size
        closes = [100.0] * size
        highs[10], highs[20], highs[30] = 107.5, 100.0, 102.0
        lows[11], lows[22] = 95.0, 97.0
        opens[-1], highs[-1], lows[-1], closes[-1] = 102.1, 102.6, 102.0, 102.4
        swings = (
            [(10, 107.5), (20, 100.0), (30, 102.0)],
            [(11, 95.0), (22, 97.0)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 102.4, 101.0, 100.5,
                2.5, 58.0, 57.0,
                mode_cfg=MODES["intraday"],
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["direction"], "BUY")
        self.assertEqual(result["setup_type"], "Momentum breakout")
        self.assertEqual(result["quality_grade"], "A")
        self.assertLess(result["stop_loss"], 102.0)
        self.assertGreaterEqual(result["rr"], 1.5)

    def test_wider_stop_rejects_breakout_when_structure_leaves_too_little_room(self):
        size = 40
        opens = [100.0] * size
        highs = [100.2] * size
        lows = [99.8] * size
        closes = [100.0] * size
        highs[10], highs[20], highs[30] = 106.5, 100.0, 102.0
        lows[11], lows[22] = 95.0, 97.0
        opens[-1], highs[-1], lows[-1], closes[-1] = 102.1, 102.6, 102.0, 102.4
        swings = (
            [(10, 106.5), (20, 100.0), (30, 102.0)],
            [(11, 95.0), (22, 97.0)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 102.4, 101.0, 100.5,
                2.5, 58.0, 57.0,
                mode_cfg=MODES["intraday"],
                timeframe="M15",
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertEqual(result["skip_reason"], "Strong opposing resistance/support")
        self.assertIn("too little room", result["confirmation"])

    def test_quiet_consolidation_alone_is_not_classified_as_chop(self):
        size = 40
        opens = [100.0] * size
        closes = [100.0] * size
        highs = [100.1] * size
        lows = [99.9] * size
        swings = (
            [(20, 102.3), (30, 102.4)],
            [(21, 97.6), (31, 97.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens,
                highs,
                lows,
                closes,
                100.0,
                100.0,
                99.0,
                1.0,
                55.0,
                54.0,
                mode_cfg=MODES["intraday"],
                ema20_history=[100.0] * size,
                ema50_history=[99.0] * size,
                timeframe="H1",
            )

        self.assertNotEqual(result["skip_reason"], "Ranging/choppy market")

    def test_directionless_alternating_candles_with_low_progress_are_chop(self):
        size = 40
        opens = [100.0] * size
        closes = [100.0] * size
        highs = [100.1] * size
        lows = [99.9] * size
        for index in range(size - 8, size):
            closes[index] = 100.03 if index % 2 == 0 else 99.97
            opens[index] = 99.97 if index % 2 == 0 else 100.03
        swings = (
            [(20, 100.3), (30, 100.4)],
            [(21, 99.6), (31, 99.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens,
                highs,
                lows,
                closes,
                closes[-1],
                100.0,
                99.0,
                1.0,
                55.0,
                54.0,
                mode_cfg=MODES["intraday"],
                ema20_history=[100.0] * size,
                ema50_history=[99.0] * size,
                timeframe="H1",
            )

        self.assertEqual(result["skip_reason"], "Ranging/choppy market")

    def test_futures_proxy_context_cannot_create_an_actionable_entry(self):
        closes = [100.0 + index * 0.1 for index in range(40)]
        data = market_data.OHLCVData(
            [value - 0.02 for value in closes],
            [value + 0.05 for value in closes],
            [value - 0.05 for value in closes],
            closes,
            [10.0] * len(closes),
            spot_price=closes[-1],
            price_source="yf_futures",
            candle_source="yf_futures",
        )
        decision = {
            "status": "MODERATE ENTRY",
            "direction": "BUY",
            "setup": "Fast momentum pullback",
            "confirmation": "Test plan",
            "entry_low": 103.0,
            "entry_high": 104.0,
            "invalidation": 102.0,
            "stop_loss": 102.0,
            "tp1": 106.0,
            "tp2": 0.0,
            "tp3": 0.0,
            "rr": 2.0,
            "quality_checks": [],
        }
        with patch.object(engine, "_momentum_pullback_decision", return_value=decision):
            analysis = engine._analyze_simple_data(
                data, "M15", MODES["intraday"]
            )

        self.assertEqual(analysis.action, "WAIT")
        self.assertEqual(analysis.stop_loss, 0.0)
        self.assertEqual(analysis.price_source, "yf_futures")
        self.assertIn("futures-proxy data is context only", analysis.wait_reason)
        self.assertEqual(
            analysis.institutional_report["trade_action"], "NO TRADE"
        )

    def test_rule_based_plan_reports_no_untested_probability_or_fake_size(self):
        closes = [100.0 + index * 0.1 for index in range(40)]
        data = market_data.OHLCVData(
            [value - 0.02 for value in closes],
            [value + 0.05 for value in closes],
            [value - 0.05 for value in closes],
            closes,
            [10.0] * len(closes),
            spot_price=closes[-1],
            price_source="spot",
            candle_source="spot_normalized_futures",
        )
        decision = {
            "status": "MODERATE ENTRY",
            "direction": "BUY",
            "setup": "Early momentum pullback continuation",
            "confirmation": "Direction and location agree; entry is early.",
            "entry_low": closes[-1] - 0.2,
            "entry_high": closes[-1] + 0.2,
            "invalidation": closes[-1] - 1.0,
            "stop_loss": closes[-1] - 1.0,
            "tp1": closes[-1] + 2.0,
            "tp2": 0.0,
            "tp3": 0.0,
            "rr": 2.0,
            "setup_type": "EMA20 retest",
            "entry_type": "pullback_continuation",
            "quality_grade": "B",
            "quality_checks": ["Direction", "Entry location"],
        }
        with patch.object(
            engine, "_momentum_pullback_decision", return_value=decision
        ):
            analysis = engine._analyze_simple_data(
                data, "M15", MODES["intraday"]
            )

        summary = analysis.institutional_report["decision_summary"]
        self.assertEqual(analysis.action, "BUY")
        self.assertEqual(analysis.win_probability, 0)
        self.assertEqual(analysis.confidence_score, 75)
        self.assertEqual(summary["action"], "BUY")
        self.assertEqual(summary["rule_based_setup_quality"], "B")
        self.assertIsNone(summary["position_size"])
        self.assertFalse(summary["execution_costs_applied"])
        card = formatting._simple_analysis_card(analysis)
        self.assertIn("WHAT TO DO", card)
        self.assertIn("HOW IT IS ANALYZING", card)
        self.assertIn("TRADE PLAN", card)
        self.assertIn("Entry status  : 🟢 BUY", card)
        self.assertIn(
            "selected-timeframe close below 102.90",
            " ".join(card.split()),
        )
        self.assertNotIn("Position size", card)
        self.assertNotIn("Reference spread screen", card)

    def test_weighted_signal_card_shows_real_values_and_wait_actionability(self):
        analysis = SimpleNamespace(
            action="WAIT",
            directional_indication="BUY",
            signal_category="EARLY",
            signal_label="EARLY BUY",
            setup_status="DEVELOPING",
            signal_status="DEVELOPING",
            analysis_mode="intraday",
            trade_type="Intraday",
            timeframe="M15",
            market_condition="BULLISH",
            market_regime="BULLISH_TREND",
            market_structure="HH_HL",
            price_action_setup="LIQUIDITY_SWEEP",
            key_zone="Sweep and reclaim of support",
            current_confirmation="Waiting for the moderate score threshold.",
            wait_reason="Score is below the configured moderate threshold.",
            price=2350.0,
            entry=0.0,
            stop_loss=0.0,
            tp1=0.0,
            tp2=0.0,
            tp3=0.0,
            invalidation=0.0,
            entry_zone_low=0.0,
            entry_zone_high=0.0,
            moderate_entry_low=0.0,
            moderate_entry_high=0.0,
            confidence_score=55,
            buy_score=55,
            sell_score=29,
            score_breakdown={"BUY": {}, "SELL": {}},
            analysis_timeframes={
                "context": {"timeframe": "H1", "direction": "BUY"},
                "setup": {"timeframe": "M15", "direction": "BUY"},
                "refinement": {"timeframe": "M5", "direction": "WAIT"},
            },
            latest_candle_timestamp=0.0,
            is_simulated=False,
            data_quality="REAL_OHLCV",
            ema20=2348.0,
            ema50=2342.0,
            rsi_value=56.0,
            atr=8.0,
            adx=22.0,
            trend="Bullish trend",
            session="London",
            htf_bias="Bullish",
            reasons_supporting=["Price swept prior lows and reclaimed support."],
            reasons_against=[],
            invalidating_conditions=[],
            setup_quality="B",
            institutional_report={
                "analysis_engine": "weighted_multi_timeframe",
                "data_quality": "REAL_OHLCV",
                "mode_rules": {
                    "context_timeframe": "H1",
                    "setup_timeframe": "M15",
                    "refinement_timeframe": "M5",
                    "early_score": 52,
                    "moderate_score": 58,
                    "strong_score": 81,
                    "minimum_target_rr": 1.5,
                    "preferred_rr": 1.8,
                    "expected_holding_bars": 32,
                    "maximum_stop_atr": 2.0,
                    "maximum_ema_distance_atr": 1.6,
                },
                "risk_policy": {
                    "risk_per_trade_fraction": 0.005,
                    "max_suggested_risk_fraction": 0.01,
                    "max_total_risk_fraction": 0.02,
                    "tp1_partial_fraction": 0.5,
                    "breakeven_after_tp1": False,
                    "structure_trailing_enabled": False,
                },
                "event_risk": {
                    "status": "UNAVAILABLE_NO_CALENDAR_FEED",
                    "reason": "No calendar feed.",
                },
                "decision_summary": {
                    "rejection_reasons": [
                        "Score is below the configured moderate threshold."
                    ],
                    "invalidation_conditions": [],
                    "spread_filter_status": "unavailable",
                },
            },
        )

        card = formatting.signal_card(analysis)

        self.assertIn("Symbol        : XAU/USD", card)
        self.assertIn("Mode          : Intraday", card)
        self.assertIn("Market trend  : Bullish", card)
        self.assertIn(
            "Price action : Price swept prior lows and reclaimed support.",
            " ".join(card.split()),
        )
        self.assertIn(
            "Setup : Potential BUY · Liquidity sweep",
            " ".join(card.split()),
        )
        self.assertIn(
            "Waiting for : MODERATE entry: score ≥58/100 (currently 55)",
            " ".join(card.split()),
        )
        self.assertIn("Entry status  : 🟡 WAIT · potential BUY", card)
        self.assertIn(
            "Entry trigger : BUY setup reaches score ≥58/100",
            " ".join(card.split()),
        )
        self.assertNotIn("Stoch", card)
        self.assertNotIn("MACD", card)
        self.assertNotIn("BUY 55/100", card)

        analysis.action = "BUY"
        analysis.signal_category = "MODERATE"
        analysis.signal_label = "MODERATE BUY"
        analysis.setup_status = "MODERATE ENTRY"
        analysis.setup_quality = "A"
        analysis.confidence_score = 70
        analysis.buy_score = 70
        analysis.entry = 2350.0
        analysis.stop_loss = 2340.0
        analysis.tp1 = 2365.0
        analysis.tp2 = 2370.0
        analysis.tp3 = 2385.0
        analysis.invalidation = 2342.0
        analysis.entry_zone_low = 2349.0
        analysis.entry_zone_high = 2351.0
        analysis.moderate_entry_low = 2349.0
        analysis.moderate_entry_high = 2351.0
        analysis.institutional_report["decision_summary"]["rejection_reasons"] = []
        analysis.institutional_report["decision_summary"]["invalidation_conditions"] = [
            "A completed M15 close below 2342.00 invalidates the plan."
        ]
        card = formatting.signal_card(analysis)
        self.assertIn("Entry status  : 🟢 BUY", card)
        self.assertIn(
            "No blocker — entry conditions are met.",
            " ".join(card.split()),
        )
        self.assertIn(
            "A completed M15 close below 2342.00 invalidates the plan.",
            " ".join(card.split()),
        )
        self.assertIn("TP1", card)

    def test_only_strong_rsi_disagreement_vetoes_the_entry(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.35, 110.0, 111.5,
                2.5, 34.0, 38.0,
                mode_cfg=MODES["intraday"],
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertEqual(result["direction"], "BUY")
        self.assertIn("disagrees", result["setup"])

    def test_rsi_below_45_without_strong_disagreement_is_only_a_soft_filter(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.35, 110.0, 111.5,
                2.5, 44.0, 43.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["direction"], "BUY")
        self.assertIn("does not strongly disagree", result["confirmation"])

    def test_wider_pivot_radius_ignores_minor_timeframe_fluctuation(self):
        highs = [1.0, 2.0, 3.0, 2.0, 4.0, 3.0, 2.0, 1.0]
        lows = [-value for value in highs]

        one_bar_highs, _ = engine._local_swings(highs, lows, pivot_radius=1)
        broad_highs, _ = engine._local_swings(highs, lows, pivot_radius=2)

        self.assertIn((2, 3.0), one_bar_highs)
        self.assertNotIn((2, 3.0), broad_highs)
        self.assertIn((4, 4.0), broad_highs)

    def test_neutral_rsi_does_not_add_a_second_entry_confirmation_gate(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with patch.object(engine, "_local_swings", return_value=swings):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.35, 110.0, 111.5,
                2.5, 47.0, 46.0,
                mode_cfg=self._legacy_entry_test_mode(),
                timeframe="M15",
            )

        self.assertEqual(result["status"], "MODERATE ENTRY")
        self.assertEqual(result["direction"], "BUY")
        self.assertTrue(
            any("RSI momentum is recovering" in item for item in result["quality_checks"])
        )
        self.assertIn("RSI 47.0 supports momentum", result["confirmation"])

    def test_bounded_pivot_box_blocks_an_otherwise_valid_entry(self):
        opens, highs, lows, closes = self._bullish_pullback_candles()
        swings = (
            [(20, 109.0), (32, 112.55)],
            [(22, 105.0), (35, 109.7)],
        )

        with (
            patch.object(engine, "_local_swings", return_value=swings),
            patch.object(
                engine, "_is_boxed_between_swing_levels", return_value=True
            ),
        ):
            result = engine._momentum_pullback_decision(
                opens, highs, lows, closes, 110.35, 110.0, 111.5,
                2.5, 55.0, 54.0,
                mode_cfg=MODES["intraday"],
            )

        self.assertEqual(result["status"], "WAIT")
        self.assertIn("boxed", result["setup"])
        self.assertEqual(result["tp1"], 0.0)

    def test_bounded_pivot_box_requires_repeated_bracketing_levels(self):
        closes = [100.0] * 20
        closes[-3:] = [100.4, 100.5, 100.6]
        swing_highs = [(12, 101.0), (16, 101.2)]
        swing_lows = [(13, 99.8), (17, 99.9)]

        self.assertTrue(
            engine._is_boxed_between_swing_levels(
                100.6,
                1.0,
                closes,
                swing_highs,
                swing_lows,
                MODES["intraday"].momentum_pullback,
            )
        )
        self.assertFalse(
            engine._is_boxed_between_swing_levels(
                101.3,
                1.0,
                closes,
                swing_highs,
                swing_lows,
                MODES["intraday"].momentum_pullback,
            )
        )

    def test_refresh_analysis_commands_refresh_live_quote_without_dropping_candles(self):
        with patch.object(market_data, "invalidate_cache") as invalidate, \
             patch.object(market_data, "invalidate_price_cache") as refresh_price:
            callbacks._invalidate_refresh_market_data("analyze")

        invalidate.assert_not_called()
        refresh_price.assert_called_once_with()

    def test_non_market_refresh_commands_keep_market_data_cache(self):
        with patch.object(market_data, "invalidate_cache") as invalidate:
            callbacks._invalidate_refresh_market_data("news")

        invalidate.assert_not_called()

    def test_ohlcv_cleanup_keeps_columns_and_timestamps_aligned(self):
        quote = {
            "open": [100.0, 101.0, None, 103.0],
            "high": [101.0, 102.0, 103.0, 104.0],
            "low": [99.0, 100.0, 101.0, 102.0],
            "close": [100.5, 101.5, 102.5, 103.5],
            "volume": [10.0, 20.0, 30.0, 40.0],
        }

        opens, highs, lows, closes, volumes, timestamps = (
            market_data._aligned_ohlcv_rows(quote, [1, 2, 3, 4])
        )

        self.assertEqual(opens, [100.0, 101.0, 103.0])
        self.assertEqual(highs, [101.0, 102.0, 104.0])
        self.assertEqual(lows, [99.0, 100.0, 102.0])
        self.assertEqual(closes, [100.5, 101.5, 103.5])
        self.assertEqual(volumes, [10.0, 20.0, 40.0])
        self.assertEqual(timestamps, [1.0, 2.0, 4.0])

    def test_higher_timeframe_aggregation_discards_partial_utc_buckets(self):
        data = market_data.OHLCVData(
            opens=list(range(100, 109)),
            highs=list(range(101, 110)),
            lows=list(range(99, 108)),
            closes=list(range(100, 109)),
            volumes=[1.0] * 9,
            timestamps=[3600 * i for i in range(1, 10)],
        )

        result = market_data._aggregate_bars(data, 4)

        # 01:00–04:00 is a partial UTC bucket, and the final bucket is also
        # incomplete, so neither may be treated as H4.
        self.assertEqual(result.timestamps, [14400.0])
        self.assertEqual(result.opens, [103])
        self.assertEqual(result.closes, [106])

    def test_liquidity_sweep_uses_the_prior_range(self):
        from src.analysis import institutional

        highs = [100.0] * 20 + [105.0]
        lows = [99.0] * 20 + [95.0]
        closes = [99.5] * 20 + [100.5]
        opens = [99.5] * 21

        smc = institutional._smc(
            opens, highs, lows, closes, [100.0] * 21, 1.0,
            {"trend": "RANGING", "choch": "NONE"},
        )

        self.assertEqual(smc["liquidity_sweep"], "BULLISH")

    def test_spot_source_selection_accepts_swissquote_when_goldapi_fails(self):
        self.assertEqual(
            market_data._first_valid_spot([RuntimeError("down"), 4455.25]),
            4455.25,
        )
        self.assertIsNone(market_data._first_valid_spot([None, 0.0, 250.0]))

    def test_spot_source_selection_rejects_materially_inconsistent_quotes(self):
        self.assertIsNone(
            market_data._first_valid_spot([2350.0, 4480.0])
        )
        self.assertIsNone(
            market_data._first_valid_spot([2350.0], reference=4480.0)
        )
        self.assertEqual(
            market_data._first_valid_spot([2350.0, 4480.0], reference=4480.0),
            4480.0,
        )

    def test_swissquote_is_authoritative_and_large_gap_marks_data_unusable(self):
        selected, reason = market_data._select_swissquote_spot(
            3658.0,
            3661.0,
        )
        self.assertEqual(selected, 3658.0)
        self.assertEqual(reason, "")

        selected, reason = market_data._select_swissquote_spot(
            3658.0,
            3685.0,
        )
        self.assertEqual(selected, 3658.0)
        self.assertIn("$27.00", reason)

        selected, reason = market_data._select_swissquote_spot(
            None,
            3685.0,
        )
        self.assertIsNone(selected)
        self.assertIn("Swissquote", reason)

    def test_executable_gold_quote_requires_a_fresh_spread_consistent_bbo(self):
        snapshot_time = time.time()
        with patch.object(market_data, "_price_source_cache", "spot"), patch.object(
            market_data,
            "_price_bbo_cache",
            (4455.0, 4455.2, snapshot_time),
        ):
            quote = market_data.get_cached_gold_quote(4455.1)

        self.assertEqual(quote["symbol"], "XAU/USD")
        self.assertEqual(quote["bid"], 4455.0)
        self.assertEqual(quote["ask"], 4455.2)
        self.assertTrue(quote["spread_available"])

        with patch.object(market_data, "_price_source_cache", "spot"), patch.object(
            market_data,
            "_price_bbo_cache",
            (4455.0, 4455.2, snapshot_time - market_data.PRICE_TTL - 3),
        ):
            stale = market_data.get_cached_gold_quote(4455.1)
        self.assertIsNone(stale["bid"])
        self.assertIsNone(stale["ask"])
        self.assertFalse(stale["spread_available"])

    def test_support_one_is_nearest_support(self):
        highs = [101.0] * 25
        lows = [100.0] * 25
        closes = [100.0] * 25
        lows[5] = 95.0
        lows[15] = 90.0

        _, _, support1, support2 = engine.find_sr_levels(
            highs, lows, closes, price=100.0, atr=1.0, timeframe="M1"
        )

        self.assertEqual(support1, 95.0)
        self.assertEqual(support2, 90.0)

    def test_new_directional_candlestick_patterns_are_scored(self):
        bullish = (
            "Three Inside Up",
            "Bullish Kicker",
            "Bullish Abandoned Baby",
            "Bullish Belt Hold",
            "Bullish Counterattack",
        )
        bearish = (
            "Three Inside Down",
            "Bearish Kicker",
            "Bearish Abandoned Baby",
            "Bearish Belt Hold",
            "Bearish Counterattack",
        )

        for pattern in bullish:
            self.assertEqual(engine.candle_signal(pattern), "BUY", pattern)
        for pattern in bearish:
            self.assertEqual(engine.candle_signal(pattern), "SELL", pattern)

    def test_exact_vote_tie_cannot_become_a_directional_signal(self):
        self.assertEqual(
            engine._select_direction(
                buy_score=0.70,
                sell_score=0.60,
                buy_votes=5,
                sell_votes=5,
                min_votes=2,
            ),
            "NEUTRAL",
        )
        self.assertEqual(
            engine._select_direction(
                buy_score=0.70,
                sell_score=0.60,
                buy_votes=6,
                sell_votes=5,
                min_votes=2,
            ),
            "BUY",
        )

    def test_analysis_card_shows_unconfirmed_directional_indication(self):
        analysis = MarketAnalysis(
            price=4350.0,
                timeframe="H1",
            bias="Bearish",
            trend="Bearish",
            strength="Moderate",
            momentum="Bearish",
            confidence=75,
            entry=4350.0,
            stop_loss=4370.0,
            tp1=4310.0,
            tp2=4280.0,
            rr_ratio=2.0,
            action="WAIT",
            wait_reason="<confirmation> required",
            resistance1=4370.0,
            resistance2=4400.0,
            support1=4310.0,
            support2=4280.0,
            breakout=False,
            reversal=False,
            liquidity_zone="4310.0 — 4330.0",
            directional_indication="SELL",
            setup_grade="B",
            institutional_report={
                "skipped_setup": {
                    "mode": "INTRADAY",
                    "timeframe": "H1",
                    "direction": "SELL",
                    "setup_type": "Pullback",
                    "skip_reason": "Confirmation not complete",
                    "detail": "A minor swing break is still required.",
                },
            },
        )

        with patch.object(
            formatting,
            "market_status",
            return_value={"is_open": True, "note": "test"},
        ):
            card = formatting.analysis_card(analysis)

        self.assertIn("WHAT TO DO", card)
        self.assertIn("Entry status : 🟡 WAIT · potential SELL", " ".join(card.split()))
        self.assertIn("&lt;confirmation&gt; required", card)
        self.assertIn("Entry trigger :", card)
        self.assertIn("SKIPPED SETUP", card)
        self.assertIn(
            "A minor swing break is still required.",
            " ".join(card.split()),
        )
        self.assertNotIn("Awaiting confirmation", card)
        self.assertNotIn("Engine note", card)

    def test_analysis_card_explains_stale_candles_and_labels_spot_as_reference(self):
        analysis = MarketAnalysis(
            price=3569.15,
            timeframe="M15",
            bias="Unclear",
            trend="Transitioning / unclear",
            strength="Unclear",
            momentum="Unavailable — required candles are stale or missing",
            confidence=0,
            entry=0.0,
            stop_loss=0.0,
            tp1=0.0,
            tp2=0.0,
            rr_ratio=0.0,
            action="WAIT",
            wait_reason="Context M30 data stale; Setup M15 data stale.",
            resistance1=0.0,
            resistance2=0.0,
            support1=0.0,
            support2=0.0,
            breakout=False,
            reversal=False,
            liquidity_zone="Not detected",
            price_source="spot",
            data_quality="PARTIAL_OR_UNVERIFIED",
            market_structure="UNAVAILABLE",
            market_condition="UNAVAILABLE",
            institutional_report={
                "analysis_engine": "weighted_multi_timeframe",
                "data_quality": "PARTIAL_OR_UNVERIFIED",
                "required_data_valid": False,
                "timeframe_reports": {
                    "context": {
                        "timeframe": "M30",
                        "data_status": "stale",
                        "direction": "WAIT",
                    },
                    "setup": {
                        "timeframe": "M15",
                        "data_status": "stale",
                        "direction": "WAIT",
                    },
                },
            },
        )

        card = formatting._simple_analysis_card(analysis)
        compact = " ".join(card.split())
        self.assertIn("Spot reference: 3,569.15", compact)
        self.assertIn("not usable for analysis", compact.lower())
        self.assertIn("M30 context candles stale", compact)
        self.assertIn("M15 setup candles stale", compact)
        self.assertIn("No entry until fresh candles arrive", compact)
        self.assertIn("Momentum : Unavailable", compact)
        self.assertIn("Not assessed — required candles stale", compact)

    def test_analysis_card_explains_stale_candles_and_labels_spot_as_reference(self):
        analysis = MarketAnalysis(
            price=3569.15,
            timeframe="M15",
            bias="Unclear",
            trend="Transitioning / unclear",
            strength="Unclear",
            momentum="Unavailable — required candles are stale or missing",
            confidence=0,
            entry=0.0,
            stop_loss=0.0,
            tp1=0.0,
            tp2=0.0,
            rr_ratio=0.0,
            action="WAIT",
            wait_reason="Context M30 data stale; Setup M15 data stale.",
            resistance1=0.0,
            resistance2=0.0,
            support1=0.0,
            support2=0.0,
            breakout=False,
            reversal=False,
            liquidity_zone="Not detected",
            price_source="spot",
            data_quality="PARTIAL_OR_UNVERIFIED",
            institutional_report={
                "analysis_engine": "weighted_multi_timeframe",
                "data_quality": "PARTIAL_OR_UNVERIFIED",
                "required_data_valid": False,
                "timeframe_reports": {
                    "context": {
                        "timeframe": "M30",
                        "data_status": "stale",
                        "direction": "WAIT",
                    },
                    "setup": {
                        "timeframe": "M15",
                        "data_status": "stale",
                        "direction": "WAIT",
                    },
                },
            },
        )

        card = formatting._simple_analysis_card(analysis)
        compact = " ".join(card.split())
        self.assertIn("Spot reference: 3,569.15", compact)
        self.assertIn("not usable for analysis", compact.lower())
        self.assertIn("M30 context candles stale", compact)
        self.assertIn("M15 setup candles stale", compact)
        self.assertIn("No entry until fresh candles arrive", compact)
        self.assertIn("Momentum : Unavailable", compact)

    def test_analysis_card_uses_selected_timeframe_only(self):
        analysis = MarketAnalysis(
            price=4350.0,
            timeframe="M15",
            bias="Bullish",
            trend="Bullish",
            strength="Strong",
            momentum="High",
            confidence=82,
            entry=4350.0,
            stop_loss=4335.0,
            tp1=4380.0,
            tp2=4400.0,
            tp3=4420.0,
            rr_ratio=2.0,
            action="BUY",
            setup_status="MODERATE ENTRY",
            signal_category="MODERATE",
            wait_reason="",
            resistance1=4360.0,
            resistance2=4380.0,
            support1=4335.0,
            support2=4310.0,
            breakout=False,
            reversal=False,
            liquidity_zone="4335.0 — 4345.0",
            directional_indication="BUY",
            confidence_score=80,
            institutional_report={
                "data_quality": "REAL_OHLCV",
                "direction": "BUY",
                "multi_timeframe": {
                    "directions": {"D1": "SELL", "H4": "SELL", "H1": "WAIT", "M15": "BUY"},
                    "scores": {"D1": 20, "H4": 20, "H1": 20, "M15": 80},
                    "aligned": False,
                },
            },
        )

        with patch.object(
            formatting,
            "market_status",
            return_value={"is_open": True, "note": "test"},
        ):
            card = formatting.analysis_card(analysis)

        self.assertIn("Symbol        : XAU/USD", card)
        self.assertIn("Mode          : Intraday", card)
        self.assertIn("Entry status  : 🟢 BUY", card)
        self.assertIn("Invalidation  :", card)
        self.assertNotIn("Mode rules", card)
        self.assertNotIn("Mode scope", card)
        self.assertNotIn("BUY parts", card)
        self.assertNotIn("M15 analysis", card)
        self.assertNotIn("D1", card)
        self.assertNotIn("H4", card)
        self.assertNotIn("MTF", card)


class CachedPriceTests(unittest.IsolatedAsyncioTestCase):
    async def test_force_refresh_bypasses_recent_cached_spot(self):
        with patch.object(
            market_data,
            "_price_cache",
            (4177.0, time.time()),
        ), patch.object(
            market_data,
            "_fetch_goldapi",
            new=AsyncMock(return_value=4178.0),
        ) as goldapi, patch.object(
            market_data,
            "_fetch_swissquote",
            new=AsyncMock(return_value=4178.2),
        ) as swissquote, patch.object(
            market_data,
            "_price_bbo_cache",
            (0.0, 0.0, 0.0),
        ), patch.object(
            market_data,
            "_price_source_cache",
            "unavailable",
        ), patch.object(
            market_data,
            "_spot_source_conflicted",
            False,
        ):
            result = await market_data.get_gold_price(force_refresh=True)
            selected_source = market_data._price_source_cache

        self.assertEqual(result, 4178.2)
        self.assertEqual(selected_source, "spot")
        goldapi.assert_awaited_once()
        swissquote.assert_awaited_once()

    async def test_inconsistent_sources_keep_swissquote_for_exits_but_not_entries(self):
        with patch.object(
            market_data,
            "_fetch_goldapi",
            new=AsyncMock(return_value=3685.0),
        ), patch.object(
            market_data,
            "_fetch_swissquote",
            new=AsyncMock(return_value=3658.0),
        ), patch.object(
            market_data,
            "_fetch_yf_last_close",
            new=AsyncMock(return_value=4526.4),
        ) as futures, patch.object(
            market_data,
            "_price_cache",
            (0.0, 0.0),
        ), patch.object(
            market_data,
            "_price_bbo_cache",
            (0.0, 0.0, 0.0),
        ), patch.object(
            market_data,
            "_price_source_cache",
            "spot",
        ), patch.object(
            market_data,
            "_spot_source_conflicted",
            False,
        ):
            result = await market_data.get_gold_price()
            selected_source = market_data._price_source_cache
            source_conflicted = market_data.spot_source_conflicted()
            quote = market_data.get_cached_gold_quote(result)

        self.assertEqual(result, 3658.0)
        self.assertEqual(selected_source, "spot")
        self.assertTrue(source_conflicted)
        futures.assert_not_awaited()
        self.assertEqual(quote["symbol"], "XAU/USD")
        self.assertEqual(quote["source"], "spot")

    async def test_spot_price_requires_swissquote_even_when_goldapi_is_available(self):
        with patch.object(
            market_data,
            "_fetch_goldapi",
            new=AsyncMock(return_value=3685.0),
        ), patch.object(
            market_data,
            "_fetch_swissquote",
            new=AsyncMock(return_value=None),
        ), patch.object(
            market_data,
            "_fetch_yf_last_close",
            new=AsyncMock(return_value=3684.0),
        ) as futures, patch.object(
            market_data,
            "_price_cache",
            (0.0, 0.0),
        ), patch.object(
            market_data,
            "_price_bbo_cache",
            (0.0, 0.0, 0.0),
        ), patch.object(
            market_data,
            "_price_source_cache",
            "spot",
        ), patch.object(
            market_data,
            "_spot_source_conflicted",
            True,
        ):
            result = await market_data.get_gold_price()
            selected_source = market_data._price_source_cache

        self.assertEqual(result, 0.0)
        self.assertEqual(selected_source, "unavailable")
        futures.assert_not_awaited()

    async def test_cached_candles_receive_a_fresh_spot_snapshot(self):
        data = market_data.OHLCVData(
            [100.0] * 30,
            [101.0] * 30,
            [99.0] * 30,
            [100.0] * 30,
            [1.0] * 30,
            spot_price=100.0,
        )
        cache = {"M15": (data, time.time())}

        with patch.object(market_data, "_ohlcv_cache", cache), \
             patch.object(
                 market_data,
                 "get_gold_price",
                 new=AsyncMock(return_value=101.25),
             ):
            result = await market_data.fetch_ohlcv("M15")

        self.assertIs(result, data)
        self.assertEqual(result.price, 101.25)


if __name__ == "__main__":
    unittest.main()