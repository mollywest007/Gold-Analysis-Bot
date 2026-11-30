"""
Tracks open trades and detects TP / SL hits.
Persists state to data/trades.json.
Fires WIN or LOSS result images via Telegram when a level is hit.
"""
import json
import logging
import math
import os
import threading
import time
from typing import List, Dict, Any, Set
from uuid import uuid4

from src.analysis.risk_policy import RISK_POLICY

logger = logging.getLogger(__name__)

TRADES_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "trades.json")

# Per-timeframe expiry — higher TFs need more time to reach their targets.
# A flat 48h was too short for H4 trades, which routinely take 3–7 days.
_TF_MAX_AGE = {
    "M1":  12 * 3600,
    "M3":  18 * 3600,
    "M5":  24 * 3600,
    "M15": 48 * 3600,
    "M30": 72 * 3600,
    "H1":  5 * 24 * 3600,   # 5 days
    "H4":  10 * 24 * 3600,  # 10 days
    "D1":  20 * 24 * 3600,  # 20 days
    "W1":  120 * 24 * 3600, # 120 days
    "MN1": 540 * 24 * 3600, # 18 months
}
_DEFAULT_MAX_TRADE_AGE = 5 * 24 * 3600
_TIMEFRAME_SECONDS = {
    "M1": 60,
    "M3": 3 * 60,
    "M5": 5 * 60,
    "M15": 15 * 60,
    "M30": 30 * 60,
    "H1": 60 * 60,
    "H4": 4 * 60 * 60,
    "D1": 24 * 60 * 60,
    "W1": 7 * 24 * 60 * 60,
    "MN1": 30 * 24 * 60 * 60,
}
_TERMINAL_STATUSES = {"sl_hit", "tp1_sl_hit", "tp1_final_hit", "tp3_hit"}
_POST_TP_REANALYSIS_SECONDS = 10 * 60
# XAU/USD cannot move tens of percent between two 15-second scans. This guard
# protects a live trade when a syntactically valid provider quote is stale or
# belongs to a different instrument.
_MAX_LIVE_QUOTE_DEVIATION = 100.0
_STORE_LOCK = threading.RLock()


def _account_key(account_id: int | str | None) -> str | None:
    """Normalize Telegram chat IDs for exact owner comparisons."""
    if account_id is None:
        return None
    return str(int(account_id))


def _normalized_symbol(symbol: Any) -> str:
    return "".join(character for character in str(symbol or "").upper() if character.isalnum())


def _is_gold_symbol(symbol: Any) -> bool:
    return _normalized_symbol(symbol) == "XAUUSD"


def _belongs_to_account(trade: Dict[str, Any], account_id: int | str | None) -> bool:
    """Return whether a record belongs to the requested account.

    Unowned records are intentionally not treated as belonging to any account.
    The old data format cannot prove which user created a trade, so exposing
    those records would reintroduce cross-account leakage.
    """
    key = _account_key(account_id)
    return key is None or str(trade.get("account_id") or "") == key


def is_active_trade(trade: Dict[str, Any]) -> bool:
    """Whether a trade still owns its timeframe.

    TP2 is terminal when no TP3 was configured.  With TP3 configured, TP2 is
    an intermediate milestone and the trade remains active until TP3 or SL.
    """
    status = trade.get("status")
    if status in ("open", "waiting_for_entry", "tp1_hit"):
        return True
    return (
        status == "tp2_hit"
        and bool(trade.get("tp3"))
        and not trade.get("tp3_hit")
    )


def lifecycle_status(trade: Dict[str, Any]) -> str:
    """Map persisted tracker codes to the plain-language lifecycle labels."""
    return {
        "waiting_for_entry": "WAITING FOR ENTRY",
        "open": "ACTIVE",
        "tp1_hit": "TP1 REACHED",
        "tp2_hit": "TP2 REACHED",
        "tp3_hit": "TP3 REACHED",
        "tp1_final_hit": "TP1 REACHED",
        "sl_hit": "STOP LOSS HIT",
        "tp1_sl_hit": "STOP LOSS HIT",
        "invalidated": "INVALIDATED",
        "expired": "EXPIRED",
    }.get(str(trade.get("status") or "").lower(), "UNKNOWN")


def _mark_terminal(
    trade: Dict[str, Any],
    status: str,
    close_reason: str,
    exit_evidence: Dict[str, Any] = None,
) -> None:
    """Record an irreversible terminal transition and its result notification."""
    trade["status"] = status
    trade["lifecycle_status"] = lifecycle_status(trade)
    trade["closed_at"] = time.time()
    trade["close_reason"] = close_reason
    if exit_evidence:
        trade["exit_evidence"] = exit_evidence
    # The alert layer consumes this only after Telegram delivery succeeds.
    trade["result_notification_pending"] = True


def _load() -> List[Dict[str, Any]]:
    with _STORE_LOCK:
        try:
            with open(TRADES_PATH, "r") as f:
                data = json.load(f)
            trades = data.get("trades", []) if isinstance(data, dict) else []
            return trades if isinstance(trades, list) else []
        except (FileNotFoundError, json.JSONDecodeError):
            return []


def _save(trades: List[Dict[str, Any]]) -> None:
    with _STORE_LOCK:
        os.makedirs(os.path.dirname(TRADES_PATH), exist_ok=True)
        with open(TRADES_PATH, "w") as f:
            json.dump({"trades": trades}, f, indent=2)


def open_trade(
    direction: str,
    entry: float,
    sl: float,
    tp1: float,
    tp2: float,
    timeframe: str,
    confidence: int,
    rr_ratio: float,
    tp3: float = None,
    atr: float = 0.0,
    mode: str = "",
    limit_entry: float = None,
    account_id: int | str | None = None,
    allow_same_timeframe_mode: bool = False,
    symbol: str = "XAU/USD",
    waiting_for_entry: bool = False,
    invalidation_level: float | None = None,
    minimum_rr: float | None = None,
    risk_fraction: float | None = None,
    minimum_target_gap: float | None = None,
    reference_spread: float | None = None,
    reference_spread_status: str = "unavailable",
    reference_spread_rr: float | None = None,
    stop_widened_to_atr_floor: bool = False,
) -> bool:
    trades = _load()

    # Reject malformed plans before they can be broadcast or persisted.  A
    # reversed target ladder makes the TP/SL checker report the wrong milestone
    # (for example TP2 before TP1) and is never a valid trade plan.
    try:
        entry = float(entry)
        sl = float(sl)
        tp1 = float(tp1)
        rr_ratio = float(rr_ratio)
        atr = float(atr or 0.0)
        if not math.isfinite(atr) or atr < 0:
            raise ValueError("ATR must be a finite non-negative value.")
        tp2 = (
            float(tp2)
            if tp2 is not None and float(tp2) > 0
            else None
        )
        tp3 = (
            float(tp3)
            if tp3 is not None and float(tp3) > 0
            else None
        )
        limit_entry = (
            float(limit_entry)
            if limit_entry is not None and float(limit_entry) > 0
            else None
        )
        invalidation_level = (
            float(invalidation_level)
            if invalidation_level is not None
            else None
        )
        minimum_rr = float(minimum_rr) if minimum_rr is not None else None
        risk_fraction = (
            float(risk_fraction)
            if risk_fraction is not None
            else RISK_POLICY.risk_per_trade_fraction
        )
        minimum_target_gap = (
            float(minimum_target_gap)
            if minimum_target_gap is not None
            else None
        )
        reference_spread = (
            float(reference_spread)
            if reference_spread is not None
            else None
        )
        reference_spread_rr = (
            float(reference_spread_rr)
            if reference_spread_rr is not None
            else None
        )
        reference_spread_status = str(
            reference_spread_status or "unavailable"
        ).lower()
    except (TypeError, ValueError):
        logger.error(f"[{timeframe}] Trade open rejected — non-numeric plan.")
        return False

    plan_levels = [entry, sl, tp1, rr_ratio, atr]
    plan_levels.extend(value for value in (tp2, tp3, limit_entry) if value is not None)
    plan_levels.extend(
        value for value in (
            minimum_target_gap,
            reference_spread,
            reference_spread_rr,
        )
        if value is not None
    )
    positive_levels = [entry, sl, tp1]
    positive_levels.extend(
        value for value in (tp2, tp3, limit_entry) if value is not None
    )
    if (
        any(not math.isfinite(value) for value in plan_levels)
        or any(value <= 0 for value in positive_levels)
        or atr < 0
        or not math.isfinite(risk_fraction)
        or (minimum_rr is not None and not math.isfinite(minimum_rr))
        or (
            minimum_target_gap is not None
            and minimum_target_gap <= 0
        )
        or (reference_spread is not None and reference_spread < 0)
        or (
            reference_spread_rr is not None
            and reference_spread_rr <= 0
        )
        or reference_spread_status not in {"passed", "rejected", "unavailable"}
        or reference_spread_status == "rejected"
        or (
            reference_spread_status == "passed"
            and (reference_spread is None or reference_spread_rr is None)
        )
    ):
        logger.error(f"[{timeframe}] Trade open rejected — plan contains invalid levels.")
        return False

    if waiting_for_entry:
        if limit_entry is None:
            logger.error(
                f"[{timeframe}] Pending plan rejected — a limit entry is required."
            )
            return False
        # The pending level is the planned entry basis. No separate market
        # price is silently substituted when the level is eventually touched.
        entry = limit_entry

    if (
        not (0 < risk_fraction <= RISK_POLICY.max_suggested_risk_fraction)
        or (minimum_rr is not None and minimum_rr <= 0)
        or (
            invalidation_level is not None
            and (
                not math.isfinite(invalidation_level)
                or invalidation_level <= 0
            )
        )
    ):
        logger.error(f"[{timeframe}] Trade open rejected — invalid risk policy or invalidation.")
        return False

    if direction == "BUY":
        valid = (
            sl < entry < tp1
            and (tp2 is None or tp1 < tp2)
            and (tp3 is None or (tp2 is not None and tp2 < tp3))
        )
    elif direction == "SELL":
        valid = (
            sl > entry > tp1
            and (tp2 is None or tp1 > tp2)
            and (tp3 is None or (tp2 is not None and tp2 > tp3))
        )
    else:
        valid = False
    if not valid or not _is_gold_symbol(symbol):
        logger.error(
            f"[{timeframe}] Trade open rejected — invalid symbol or {direction} levels: "
            f"entry={entry:.2f} sl={sl:.2f} tp1={tp1:.2f} "
            f"tp2={tp2 if tp2 is not None else 'none'} tp3={tp3}"
        )
        return False
    if minimum_target_gap is not None and (
        (tp2 is not None and abs(tp2 - tp1) + 1e-9 < minimum_target_gap)
        or (
            tp3 is not None
            and tp2 is not None
            and abs(tp3 - tp2) + 1e-9 < minimum_target_gap
        )
    ):
        logger.error(
            "[%s] Trade open rejected — TP2/TP3 are inside the minimum "
            "structural spacing of %.5f.",
            timeframe,
            minimum_target_gap,
        )
        return False
    actual_rr = abs(tp1 - entry) / abs(entry - sl)
    if minimum_rr is not None and actual_rr + 1e-9 < minimum_rr:
        logger.error(
            "[%s] Trade open rejected — first structural target R:R 1:%.2f "
            "is below the configured 1:%.2f minimum.",
            timeframe,
            actual_rr,
            minimum_rr,
        )
        return False
    # The first target is authoritative; never persist an approximate or stale
    # caller-supplied ratio in place of the value implied by the actual levels.
    rr_ratio = actual_rr

    # One timeframe represents one trade plan per account. Never replace or
    # stack an active trade just because a later analysis moved the entry.
    # Direct callers from older maintenance/test code may omit an owner. Such
    # records are stored as unassigned and are never returned by any
    # account-scoped query. All Telegram entry paths pass a real account_id.
    account_key = _account_key(account_id)

    if account_key is not None:
        active_account_trades = [
            trade for trade in trades
            if _belongs_to_account(trade, account_key) and is_active_trade(trade)
        ]
        active_count = sum(
            1 for trade in active_account_trades
        )
        if active_count >= RISK_POLICY.max_simultaneous_setups:
            logger.info(
                "[%s] Trade open skipped — account setup cap (%s) reached.",
                timeframe,
                RISK_POLICY.max_simultaneous_setups,
            )
            return False
        active_risk = 0.0
        for trade in active_account_trades:
            try:
                existing_risk = float(
                    trade.get("risk_fraction")
                    if trade.get("risk_fraction") is not None
                    else RISK_POLICY.risk_per_trade_fraction
                )
            except (TypeError, ValueError, OverflowError):
                existing_risk = float("nan")
            if not math.isfinite(existing_risk) or not 0 < existing_risk <= RISK_POLICY.max_suggested_risk_fraction:
                # Legacy or corrupted records cannot be assumed to have zero
                # exposure; count them at the configured maximum suggestion.
                existing_risk = RISK_POLICY.max_suggested_risk_fraction
            active_risk += existing_risk
        if active_risk + risk_fraction > RISK_POLICY.max_total_risk_fraction + 1e-12:
            logger.info(
                "[%s] Trade open skipped — account exposure %.2f%% plus new "
                "risk %.2f%% exceeds the %.2f%% aggregate cap.",
                timeframe,
                active_risk * 100,
                risk_fraction * 100,
                RISK_POLICY.max_total_risk_fraction * 100,
            )
            return False

    for t in trades:
        same_timeframe_slot = (
            t.get("timeframe") == timeframe
            and (
                not allow_same_timeframe_mode
                or t.get("mode") == mode
            )
        )
        if (
            is_active_trade(t)
            and same_timeframe_slot
            and _belongs_to_account(t, account_key)
        ):
            logger.info(
                f"[{timeframe}] Trade open skipped — active {t.get('direction')} "
                f"trade {t.get('id')} already owns this timeframe for account {account_key}."
            )
            return False

    expected_holding_bars = None
    maximum_age_seconds = None
    try:
        from src.analysis.modes import MODES, resolve_momentum_pullback_profile

        mode_cfg = MODES.get(str(mode or "").lower())
        timeframe_seconds = _TIMEFRAME_SECONDS.get(timeframe)
        if mode_cfg is not None and timeframe_seconds is not None:
            profile = resolve_momentum_pullback_profile(mode_cfg, timeframe)
            expected_holding_bars = profile.expected_holding_bars
            maximum_age_seconds = expected_holding_bars * timeframe_seconds
    except (ImportError, ValueError):
        logger.warning(
            "Could not resolve mode/timeframe holding window for %s/%s; "
            "using the legacy timeframe expiry.",
            mode,
            timeframe,
        )

    trade = {
        "id":          uuid4().hex,
        "account_id":  account_key,
        "symbol":      "XAU/USD",
        "direction":   direction,
        "entry":       entry,
        # Optional pullback/limit level shown in the alert. ``entry`` remains
        # the canonical market-entry basis for tracking until a broker fill
        # price is available.
        "limit_entry": limit_entry,
        "sl":          sl,
        "tp1":         tp1,
        "tp2":         tp2,
        "tp3":         tp3,
        "timeframe":   timeframe,
        "mode":        mode or "unknown",
        "expected_holding_bars": expected_holding_bars,
        "maximum_age_seconds": maximum_age_seconds,
        "confidence":  confidence,
        "rr_ratio":    rr_ratio,
        "atr":         atr if atr > 0 else None,
        "risk_distance": round(abs(entry - sl), 5),
        "tp1_distance": round(abs(tp1 - entry), 5),
        "stop_distance_atr": (
            round(abs(entry - sl) / atr, 4) if atr > 0 else None
        ),
        "stop_widened_to_atr_floor": bool(stop_widened_to_atr_floor),
        "opened_at":   time.time(),
        "status":      "waiting_for_entry" if waiting_for_entry else "open",
        "invalidation_level": invalidation_level,
        "minimum_rr": minimum_rr,
        "risk_fraction": risk_fraction,
        "minimum_target_gap": minimum_target_gap,
        "reference_spread": reference_spread,
        "reference_spread_status": reference_spread_status,
        "reference_spread_rr": reference_spread_rr,
        "lifecycle_status": (
            "WAITING FOR ENTRY" if waiting_for_entry else "ACTIVE"
        ),
        "tp1_hit":     False,
        "tp2_hit":     False,
        "tp3_hit":     False,
    }
    trades.append(trade)
    _save(trades)
    targets = f"TP1={tp1:.2f}"
    if tp2 is not None:
        targets += f"  TP2={tp2:.2f}"
    if tp3:
        targets += f"  TP3={tp3:.2f}"
    logger.info(
        f"Trade opened: XAU/USD {direction} @ {entry:.2f}  "
        f"SL={sl:.2f}  {targets}"
    )
    return True


def cancel_trade(
    trade_id: str, account_id: int | str | None = None
) -> bool:
    """Roll back a just-created trade when its entry alert was not delivered.

    This is intentionally limited to untouched ``open`` records.  A trade that
    has reached a milestone or terminal state is never deleted by a delivery
    rollback, so notification retries and history remain safe.
    """
    trade_id = str(trade_id or "")
    if not trade_id:
        return False
    trades = _load()
    account_key = _account_key(account_id)
    for index, trade in enumerate(trades):
        if (
            str(trade.get("id") or "") != trade_id
            or (account_key is not None and not _belongs_to_account(trade, account_key))
            or trade.get("status") not in ("open", "waiting_for_entry")
            or trade.get("tp1_hit")
            or trade.get("tp2_hit")
            or trade.get("tp3_hit")
        ):
            continue
        del trades[index]
        _save(trades)
        logger.info(
            "[%s] Rolled back undelivered trade %s.",
            trade.get("timeframe", "?"),
            trade_id,
        )
        return True
    return False


def check_trades(current_price: float, recent_high: float = None,
                  recent_low: float = None,
                  tf_extremes: Dict[str, Any] = None,
                  account_id: int | str | None = None,
                  bid: float = None,
                  ask: float = None,
                  symbol: str = "XAU/USD",
                  price_source: str = "spot") -> List[Dict[str, Any]]:
    """
    Evaluate all open trades against current_price.

    recent_high/recent_low (deprecated): retained for call compatibility, but
    never used as exit evidence. A live executable quote must reach the stored
    stop before an SL transition; verified post-entry candle extremes may still
    detect target touches.

     tf_extremes (optional): raw timeframe keys such as "M15" or "H1", or
     combined-mode (mode, timeframe) keys such as ("scalp", "M15") —
     each value is the high/low of that candle since the last check. Gold can
     wick through a TP/SL level for a few seconds and snap back before the
     next poll samples current_price. Per-trade keys prevent two combined
     streams using the same timeframe from sharing pre-entry candle evidence.

    Returns a list of event dicts:
      {trade, event: 'TP1'|'TP2'|'SL', exit_price}
    """
    try:
        current_price = float(current_price)
    except (TypeError, ValueError):
        logger.warning("Trade check skipped — current price is invalid.")
        return []
    if current_price <= 0:
        logger.warning("Trade check skipped — current price is unavailable.")
        return []
    live_symbol_is_gold = _is_gold_symbol(symbol)
    if not live_symbol_is_gold:
        logger.warning(
            "Trade price transitions disabled — unsupported live symbol %r.",
            symbol,
        )
    try:
        bid = float(bid) if bid is not None else None
        ask = float(ask) if ask is not None else None
    except (TypeError, ValueError):
        bid = ask = None
    if (
        bid is None
        or ask is None
        or bid <= 0
        or ask < bid
        or ask - bid > max(1.0, current_price * 0.0005)
        or abs((bid + ask) / 2 - current_price) > _MAX_LIVE_QUOTE_DEVIATION
    ):
        bid = ask = None

    trades  = _load()
    account_key = _account_key(account_id)
    events  = []
    changed = False
    tf_extremes = tf_extremes or {}

    for t in trades:
        if account_key is not None and not _belongs_to_account(t, account_key):
            continue
        status = t.get("status", "")
        # Track: open, TP1 waiting for TP2, TP2 waiting for TP3 (when tp3 exists)
        if status == "tp2_hit" and not t.get("tp3"):
            continue   # TP2 was final target — truly closed, nothing to watch
        if status not in ("open", "waiting_for_entry", "tp1_hit", "tp2_hit"):
            continue

        age = time.time() - t.get("opened_at", 0)
        try:
            stored_max_age = float(t.get("maximum_age_seconds") or 0)
        except (TypeError, ValueError):
            stored_max_age = 0.0
        max_age = (
            stored_max_age
            if stored_max_age > 0
            else _TF_MAX_AGE.get(t.get("timeframe"), _DEFAULT_MAX_TRADE_AGE)
        )
        if age > max_age:
            t["status"] = "expired"
            t["lifecycle_status"] = "EXPIRED"
            t["lifecycle_notification_event"] = "EXPIRED"
            # Expiry is intentionally silent. Do not leave a notification
            # pending for an event that has no user-facing message.
            t["lifecycle_notification_pending"] = False
            t["lifecycle_notification_suppressed_at"] = time.time()
            t["lifecycle_notification_suppression_reason"] = (
                "expired plans release their signal lock without a Telegram alert"
            )
            changed = True
            logger.info(f"Trade {t['id']} expired after {age/3600:.1f}h")
            # Return an EXPIRED event so alerts.py can release the signal lock
            # for this timeframe — without this, the TF stays permanently locked
            # and the next genuine entry signal is silently suppressed forever.
            events.append({"trade": t, "event": "EXPIRED", "exit_price": t.get("entry", 0)})
            continue

        # GC=F is a futures proxy, not the executable XAU/USD instrument.
        # Do not use it, an unverified source, or its spread as SL/TP evidence.
        # Time-based expiry remains independent of quote availability.
        if price_source != "spot" or not live_symbol_is_gold:
            logger.warning(
                "Trade %s exit check skipped — requires validated XAU/USD spot "
                "(source=%r symbol=%r).",
                t.get("id"),
                price_source,
                symbol,
            )
            continue

        d     = t["direction"]
        try:
            entry = float(t["entry"])
            sl = float(t["sl"])
            tp1 = float(t["tp1"])
            tp2_value = t.get("tp2")
            tp2 = (
                float(tp2_value)
                if tp2_value is not None and float(tp2_value) > 0
                else None
            )
        except (TypeError, ValueError):
            logger.warning(f"Trade {t.get('id')} skipped — invalid numeric levels.")
            continue
        max_quote_deviation = max(
            _MAX_LIVE_QUOTE_DEVIATION,
            abs(entry) * 0.05,
        )
        if abs(current_price - entry) > max_quote_deviation:
            logger.warning(
                "Trade %s exit check skipped — implausible live quote "
                "%.2f vs entry %.2f (max deviation %.2f).",
                t.get("id"),
                current_price,
                entry,
                max_quote_deviation,
            )
            continue
        if not _is_gold_symbol(t.get("symbol", "XAU/USD")) or (
            _normalized_symbol(t.get("symbol", "XAU/USD"))
            != _normalized_symbol(symbol)
        ):
            logger.warning(
                "Trade %s exit check skipped — stored symbol %r does not match live %r.",
                t.get("id"),
                t.get("symbol", "XAU/USD"),
                symbol,
            )
            continue
        if (
            d == "BUY" and not sl < entry
        ) or (
            d == "SELL" and not sl > entry
        ) or d not in ("BUY", "SELL"):
            logger.warning(
                f"Trade {t.get('id')} skipped — invalid {d} SL geometry "
                f"(entry={entry} sl={sl})."
            )
            continue

        if status == "waiting_for_entry":
            entry_quote = (
                ask if d == "BUY" and ask is not None
                else bid if d == "SELL" and bid is not None
                else current_price
            )
            invalidation = t.get("invalidation_level")
            try:
                invalidation = float(invalidation) if invalidation is not None else None
            except (TypeError, ValueError):
                invalidation = None
            invalidated = (
                invalidation is not None
                and (
                    (d == "BUY" and entry_quote <= invalidation)
                    or (d == "SELL" and entry_quote >= invalidation)
                )
            )
            if invalidated:
                t["status"] = "invalidated"
                t["lifecycle_status"] = "INVALIDATED"
                t["closed_at"] = time.time()
                t["close_reason"] = "pre_entry_invalidation"
                t["invalidation_evidence"] = {
                    "source": "live_bid_ask" if bid is not None and ask is not None else "live_spot",
                    "quote": entry_quote,
                    "invalidation_level": invalidation,
                    "captured_at": time.time(),
                }
                t["lifecycle_notification_event"] = "INVALIDATED"
                t["lifecycle_notification_pending"] = True
                changed = True
                events.append({
                    "trade": t,
                    "event": "INVALIDATED",
                    "exit_price": entry_quote,
                })
                continue

            entry_reached = (
                entry_quote <= entry if d == "BUY" else entry_quote >= entry
            )
            if not entry_reached:
                continue
            risk_distance = abs(entry - sl)
            reward_distance = abs(tp1 - entry)
            realized_rr = reward_distance / risk_distance if risk_distance > 0 else 0
            required_rr = t.get("minimum_rr")
            try:
                required_rr = float(required_rr) if required_rr is not None else 0.0
            except (TypeError, ValueError):
                required_rr = 0.0
            if required_rr and realized_rr < required_rr:
                t["status"] = "invalidated"
                t["lifecycle_status"] = "INVALIDATED"
                t["closed_at"] = time.time()
                t["close_reason"] = "entry_touch_failed_rr_validation"
                t["lifecycle_notification_event"] = "INVALIDATED"
                t["lifecycle_notification_pending"] = True
                t["invalidation_evidence"] = {
                    "source": "live_bid_ask" if bid is not None and ask is not None else "live_spot",
                    "quote": entry_quote,
                    "invalidation_level": invalidation,
                    "realized_rr": realized_rr,
                    "minimum_rr": required_rr,
                    "captured_at": time.time(),
                }
                changed = True
                events.append({
                    "trade": t,
                    "event": "INVALIDATED",
                    "exit_price": entry_quote,
                    "reason": (
                        f"Entry touch leaves 1:{realized_rr:.2f} R:R, "
                        f"below the configured 1:{required_rr:.2f} minimum."
                    ),
                })
                continue
            t["status"] = "open"
            t["lifecycle_status"] = "ACTIVE"
            t["activated_at"] = time.time()
            t["entry_level_touched_at"] = t["activated_at"]
            t["entry_touch_quote"] = entry_quote
            t["entry_fill_confirmed"] = False
            t["lifecycle_notification_event"] = "ENTRY"
            t["lifecycle_notification_pending"] = True
            changed = True
            events.append({
                "trade": t,
                "event": "ENTRY",
                "exit_price": entry_quote,
                "reason": "Entry level touched; broker fill is not confirmed.",
            })
            # Never use a candle range from the same scan that touched entry
            # as post-entry TP evidence.
            continue

        trade_key = (t.get("mode"), t.get("timeframe"))
        extremes = (
            tf_extremes[trade_key]
            if trade_key in tf_extremes
            else tf_extremes.get(t.get("timeframe"), (None, None))
        )
        tf_hi, tf_lo = extremes
        try:
            if tf_hi is not None:
                tf_hi = float(tf_hi)
            if tf_lo is not None:
                tf_lo = float(tf_lo)
        except (TypeError, ValueError):
            tf_hi = tf_lo = None
        if (
            tf_hi is not None
            and tf_lo is not None
            and (tf_hi <= 0 or tf_lo <= 0 or tf_lo > tf_hi)
        ):
            logger.warning(
                f"Trade {t.get('id')} skipped candle extremes — "
                f"invalid range hi={tf_hi} lo={tf_lo}."
            )
            tf_hi = tf_lo = None

        executable_price = (
            bid if d == "BUY" and bid is not None
            else ask if d == "SELL" and ask is not None
            else current_price
        )

        # A candle wick is not proof that the executable market is still at
        # the stop. SL state changes require the latest validated bid (BUY) or
        # ask (SELL), falling back to live spot only when no valid BBO exists.
        sl_hi = sl_lo = executable_price

        # This evidence supports target transitions, which may be detected
        # from validated post-entry candle extremes. Stop evidence below is
        # deliberately separate and always records the executable live quote.
        exit_evidence = {
            "source": "verified_candle"
            if tf_hi is not None and tf_lo is not None
            else "live_bid_ask" if bid is not None and ask is not None
            else "live_spot",
            "symbol": "XAU/USD",
            "timeframe": t.get("timeframe"),
            "high": tf_hi if tf_hi is not None else current_price,
            "low": tf_lo if tf_lo is not None else current_price,
            "spot": current_price,
            "bid": bid,
            "ask": ask,
            "spread": round(ask - bid, 5) if bid is not None and ask is not None else None,
            "captured_at": time.time(),
        }
        sl_exit_evidence = {
            "source": "live_bid_ask"
            if bid is not None and ask is not None
            else "live_spot",
            "symbol": "XAU/USD",
            "timeframe": t.get("timeframe"),
            "high": executable_price,
            "low": executable_price,
            "spot": current_price,
            "bid": bid,
            "ask": ask,
            "spread": round(ask - bid, 5) if bid is not None and ask is not None else None,
            "observed_candle_high": tf_hi,
            "observed_candle_low": tf_lo,
            "captured_at": time.time(),
        }

        # TP detection may use post-entry candle extremes from tf_extremes,
        # which is pre-filtered in alerts.py to include
        # only candles that opened AFTER the trade was placed, so there is no
        # risk of a pre-entry wick triggering a false win.  Using candle
        # extremes for TP catches a genuine wick between quote polls. SL
        # transitions remain quote-only because a candle wick may have retraced.
        # When no post-entry candle exists yet (new trade, fallback path in
        # alerts.py sets tf_extremes[tf] = (current_price, current_price)),
        # this collapses back to current_price — safe.
        if tf_hi is not None:
            tp_hi = max(tf_hi, executable_price)
            tp_lo = min(tf_lo, executable_price)
        else:
            tp_hi = executable_price
            tp_lo = executable_price

        tp3_val = t.get("tp3") or 0.0

        if d == "BUY":
            sl_hit    = sl_lo <= sl
            tp1_hit   = tp_hi >= tp1
            tp2_hit   = tp2 is not None and tp_hi >= tp2
            tp3_hit   = bool(tp3_val) and tp_hi >= tp3_val
            # Exit price = the level itself (what would actually have filled),
            # not current_price, since a wick may have already retraced.
            sl_exit   = sl
            tp1_exit  = tp1
            tp2_exit  = tp2
            tp3_exit  = tp3_val
        else:  # SELL
            sl_hit    = sl_hi >= sl
            tp1_hit   = tp_lo <= tp1
            tp2_hit   = tp2 is not None and tp_lo <= tp2
            tp3_hit   = bool(tp3_val) and tp_lo <= tp3_val
            sl_exit   = sl
            tp1_exit  = tp1
            tp2_exit  = tp2
            tp3_exit  = tp3_val

        candle_stop_hit = (
            tf_lo <= sl if d == "BUY" and tf_lo is not None
            else tf_hi >= sl if d == "SELL" and tf_hi is not None
            else False
        )
        if candle_stop_hit and not sl_hit:
            logger.info(
                "Trade %s stop wick ignored — validated live executable quote "
                "%.5f has not reached SL %.5f.",
                t.get("id"),
                executable_price,
                sl,
            )

        if sl_hit:
            # TP1 is a partial milestone, not a reason to move the stop. Keep
            # the original stop level active for the remaining position and
            # preserve the partial-win status when that original level is hit.
            if t.get("tp1_hit"):
                _mark_terminal(t, "tp1_sl_hit", "stop_loss", sl_exit_evidence)
                changed = True
                events.append({
                    "trade": t,
                    "event": "TP1_SL",
                    "exit_price": sl_exit,
                    "exit_evidence": sl_exit_evidence,
                })
                logger.info(
                    f"Trade {t['id']} original SL hit after TP1 partial @ "
                    f"{sl_exit:.2f} (evidence={sl_exit_evidence})"
                )
            else:
                _mark_terminal(t, "sl_hit", "stop_loss", sl_exit_evidence)
                changed = True
                events.append({
                    "trade": t,
                    "event": "SL",
                    "exit_price": sl_exit,
                    "exit_evidence": sl_exit_evidence,
                })
                logger.info(
                    f"Trade {t['id']} SL hit @ {sl_exit:.2f} "
                    f"(evidence={sl_exit_evidence})"
                )

        elif tp3_hit and tp3_val and not t.get("tp3_hit"):
            t["tp3_hit"] = True
            t["tp2_hit"] = True
            t["tp1_hit"] = True
            _mark_terminal(t, "tp3_hit", "take_profit", exit_evidence)
            # Keep the machine-readable tp3_hit status for compatibility while
            # recording the user-facing completion state and reanalysis window.
            t["all_tp_hit"] = True
            t["completion_label"] = "ALL TP HIT"
            t["tp_reanalysis_until"] = time.time() + _POST_TP_REANALYSIS_SECONDS
            changed = True
            events.append({
                "trade": t,
                "event": "TP3",
                "exit_price": tp3_exit,
                "exit_evidence": exit_evidence,
            })
            logger.info(
                f"Trade {t['id']} TP3 hit @ {tp3_exit:.2f} "
                f"(evidence={exit_evidence})"
            )

        elif tp2_hit and not t.get("tp2_hit"):
            t["tp2_hit"] = True
            t["tp1_hit"] = True   # TP1 implicitly cleared if TP2 is reached
            t["status"]  = "tp2_hit"
            changed = True
            events.append({"trade": t, "event": "TP2", "exit_price": tp2_exit})
            logger.info(f"Trade {t['id']} TP2 hit @ {tp2_exit:.2f}")

        elif tp1_hit and tp2 is None and not t.get("tp1_hit"):
            t["tp1_hit"] = True
            _mark_terminal(t, "tp1_final_hit", "take_profit", exit_evidence)
            t["completion_label"] = "FINAL STRUCTURAL TP1 HIT"
            t["tp_reanalysis_until"] = time.time() + _POST_TP_REANALYSIS_SECONDS
            changed = True
            events.append({
                "trade": t,
                "event": "TP1_FINAL",
                "exit_price": tp1_exit,
                "exit_evidence": exit_evidence,
            })
            logger.info(f"Trade {t['id']} final structural TP1 hit @ {tp1_exit:.2f}")
        elif tp1_hit and not t.get("tp1_hit"):
            t["tp1_hit"] = True
            t["status"]  = "tp1_hit"   # record partial win; trade stays tracked for TP2/TP3
            changed = True
            events.append({"trade": t, "event": "TP1", "exit_price": tp1_exit})
            logger.info(f"Trade {t['id']} TP1 hit @ {tp1_exit:.2f}")

    if changed:
        for trade in trades:
            trade["lifecycle_status"] = lifecycle_status(trade)
        _save(trades)

    return events


def open_trade_count(account_id: int | str | None = None) -> int:
    trades = _load()
    count = 0
    for t in trades:
        if _belongs_to_account(t, account_id) and is_active_trade(t):
            count += 1
    return count


def get_all_trades(account_id: int | str | None = None) -> List[Dict[str, Any]]:
    """Return account-owned trades, newest first.

    Omitting account_id is reserved for process-level maintenance and migration
    code. Telegram-facing code must always pass the current chat ID.
    """
    trades = [t for t in _load() if _belongs_to_account(t, account_id)]
    return sorted(trades, key=lambda t: t.get("opened_at", 0), reverse=True)


def get_trade_by_id(
    trade_id: str, account_id: int | str | None = None
) -> Dict[str, Any] | None:
    """Return the current persisted record for one trade."""
    trade_id = str(trade_id or "")
    if not trade_id:
        return None
    return next(
        (
            trade for trade in _load()
            if str(trade.get("id") or "") == trade_id
            and _belongs_to_account(trade, account_id)
        ),
        None,
    )


def mark_result_notification_sent(
    trade_id: str, account_id: int | str | None = None
) -> bool:
    """Consume a terminal result notification only after delivery succeeds."""
    trades = _load()
    trade_id = str(trade_id or "")
    account_key = _account_key(account_id)
    for trade in trades:
        if (
            str(trade.get("id") or "") != trade_id
            or (account_key is not None and not _belongs_to_account(trade, account_key))
        ):
            continue
        if is_active_trade(trade) or trade.get("status") not in _TERMINAL_STATUSES:
            return False
        if not trade.get("result_notification_pending"):
            return False
        trade["result_notification_pending"] = False
        trade["result_notification_sent_at"] = time.time()
        _save(trades)
        return True
    return False


def mark_cooldown_notification_pending(
    trade_id: str,
    cooldown_until: float,
    cooldown_duration: float,
    account_id: int | str | None = None,
) -> bool:
    """Record that a confirmed SL now needs a cooldown notification."""
    trades = _load()
    trade_id = str(trade_id or "")
    account_key = _account_key(account_id)
    try:
        cooldown_until = float(cooldown_until)
        cooldown_duration = float(cooldown_duration)
    except (TypeError, ValueError):
        return False
    for trade in trades:
        if (
            str(trade.get("id") or "") != trade_id
            or (account_key is not None and not _belongs_to_account(trade, account_key))
        ):
            continue
        if (
            is_active_trade(trade)
            or trade.get("status") not in {"sl_hit", "tp1_sl_hit"}
            or trade.get("cooldown_notification_sent_at")
        ):
            return False
        trade["cooldown_notification_pending"] = True
        trade["cooldown_until"] = cooldown_until
        trade["cooldown_duration_seconds"] = cooldown_duration
        _save(trades)
        return True
    return False


def mark_cooldown_notification_sent(
    trade_id: str, account_id: int | str | None = None
) -> bool:
    """Consume a cooldown notification only after Telegram delivery succeeds."""
    trades = _load()
    trade_id = str(trade_id or "")
    account_key = _account_key(account_id)
    for trade in trades:
        if (
            str(trade.get("id") or "") != trade_id
            or (account_key is not None and not _belongs_to_account(trade, account_key))
        ):
            continue
        if (
            is_active_trade(trade)
            or trade.get("status") not in {"sl_hit", "tp1_sl_hit"}
            or not trade.get("cooldown_notification_pending")
        ):
            return False
        trade["cooldown_notification_pending"] = False
        trade["cooldown_notification_sent_at"] = time.time()
        _save(trades)
        return True
    return False


def get_pending_cooldown_notifications(
    account_id: int | str | None = None,
) -> List[Dict[str, Any]]:
    """Return confirmed SL closures whose cooldown notice needs delivery."""
    return [
        trade for trade in get_all_trades(account_id)
        if trade.get("cooldown_notification_pending")
        and trade.get("status") in {"sl_hit", "tp1_sl_hit"}
        and not is_active_trade(trade)
    ]


def get_pending_result_notifications(
    account_id: int | str | None = None,
) -> List[Dict[str, Any]]:
    """Return newly closed trades whose result card still needs delivery."""
    return [
        trade for trade in get_all_trades(account_id)
        if trade.get("result_notification_pending")
        and trade.get("status") in _TERMINAL_STATUSES
        and not is_active_trade(trade)
    ]


def get_pending_lifecycle_notifications(
    account_id: int | str | None = None,
) -> List[Dict[str, Any]]:
    return [
        trade for trade in get_all_trades(account_id)
        if trade.get("lifecycle_notification_pending")
        and trade.get("lifecycle_notification_event")
        and _belongs_to_account(trade, account_id)
    ]


def mark_lifecycle_notification_sent(
    trade_id: str,
    event: str,
    account_id: int | str | None = None,
) -> bool:
    """Consume a lifecycle notice only after a Telegram send succeeds."""
    account_key = _account_key(account_id)
    trades = _load()
    for trade in trades:
        if (
            str(trade.get("id") or "") == str(trade_id or "")
            and trade.get("lifecycle_notification_pending")
            and trade.get("lifecycle_notification_event") == event
            and _belongs_to_account(trade, account_key)
        ):
            trade["lifecycle_notification_pending"] = False
            trade["lifecycle_notification_sent_at"] = time.time()
            _save(trades)
            return True
    return False


def suppress_lifecycle_notification(
    trade_id: str,
    event: str,
    reason: str,
    account_id: int | str | None = None,
) -> bool:
    """Resolve a deliberately silent lifecycle event without claiming delivery."""
    if event != "EXPIRED":
        return False
    account_key = _account_key(account_id)
    trades = _load()
    for trade in trades:
        if (
            str(trade.get("id") or "") == str(trade_id or "")
            and trade.get("lifecycle_notification_pending")
            and trade.get("lifecycle_notification_event") == event
            and _belongs_to_account(trade, account_key)
        ):
            trade["lifecycle_notification_pending"] = False
            trade["lifecycle_notification_suppressed_at"] = time.time()
            trade["lifecycle_notification_suppression_reason"] = str(reason)
            _save(trades)
            return True
    return False


def get_active_trades(account_id: int | str | None = None) -> List[Dict[str, Any]]:
    """Return every trade that still owns its timeframe.

    Keep this query next to ``is_active_trade`` so the scanner, /active panel,
    reminders, and chart context cannot disagree about whether TP2 is terminal
    or still being managed toward TP3.
    """
    active = [t for t in get_all_trades(account_id) if is_active_trade(t)]
    for trade in active:
        trade["lifecycle_status"] = lifecycle_status(trade)
    return active


def get_active_trades_for_account(
    account_id: int,
    mode: str = None,
    timeframe: str = None,
) -> List[Dict[str, Any]]:
    """Return active plans for one Telegram account.

    Records created before account isolation have no owner, so those legacy
    records are included only when their frozen mode and timeframe match the
    requesting account's profile.
    """
    # Legacy records without an owner are deliberately excluded. Matching
    # mode/timeframe is not evidence of ownership and would leak positions.
    return [
        trade
        for trade in get_active_trades(account_id)
        if _belongs_to_account(trade, account_id)
    ]


def get_stats(account_id: int | str | None = None) -> Dict[str, Any]:
    """Return win/loss/open counts and win rate for one account."""
    trades = get_all_trades(account_id)
    wins   = sum(
        1 for t in trades
        if t.get("status") in (
            "tp1_hit", "tp2_hit", "tp3_hit", "tp1_sl_hit", "tp1_final_hit"
        )
    )
    losses = sum(1 for t in trades if t.get("status") == "sl_hit")
    open_  = sum(1 for t in trades if is_active_trade(t))
    expired = sum(1 for t in trades if t.get("status") in ("expired", "replaced"))
    total_closed = wins + losses
    win_rate = round((wins / total_closed) * 100) if total_closed > 0 else 0
    return {
        "wins": wins,
        "losses": losses,
        "open": open_,
        "expired": expired,
        "total": len(trades),
        "total_closed": total_closed,
        "win_rate": win_rate,
    }
