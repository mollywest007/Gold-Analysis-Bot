import asyncio
import io
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Set, Dict, Optional

from telegram import InputFile
from telegram.ext import ContextTypes

from src.analysis import analyze, market_data
from src.analysis.market_data import (
    fetch_ohlcv,
    get_cached_gold_quote,
    get_gold_price,
    invalidate_cache,
    is_verified_spot_candle_source,
)
from src.analysis.modes import MODES, resolve_momentum_pullback_profile
from src.mode_manager import get_mode_config
from src.user_preferences import (
    COMBINED_MODE,
    get_combined_timeframes,
    get_monitoring_streams,
    get_mode as get_user_mode,
    get_mode_config as get_user_mode_config,
    get_timeframe as get_user_timeframe,
)
from src.utils.formatting import early_entry_card
from src import trade_tracker
from src.image_gen import generate_result_image

logger = logging.getLogger(__name__)
_PROCESS_STARTED_AT = time.time()
_STARTUP_EXIT_RECOVERY_SECONDS = 5 * 60

DATA_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "users.json")
MARKET_HEALTH_STATE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "data", "market_health_notifications.json"
)
_market_health_notification_lock = asyncio.Lock()
_MARKET_HEALTH_RETRY_SECONDS = 60

# Tracks the last fired direction per timeframe — persisted to disk.
# Structure: { "H1": "SELL", "M15": "BUY", ... }
_active_signal: Dict[str, str] = {}
# Direction that most recently closed on each timeframe.  A closed trade must
# not immediately reopen from the same unchanged analysis; the signal must
# first change direction before that timeframe is re-armed.
_closed_signal: Dict[str, str] = {}
# Timestamp of when each TF last fired an alert
_tf_last_fired: Dict[str, float] = {}
# A scan can take longer than the 15-second scheduler interval while charts
# are being generated.  Claims are made before Telegram I/O so an overlapping
# scan cannot send the same entry before the persistent lock is written.
_pending_signal: Dict[str, str] = {}
_scan_lock = asyncio.Lock()
# Last completed-start timestamp per account, selected mode, and stream key.
# Monotonic time avoids clock adjustments changing the per-mode scan schedule.
_last_analysis_scan_at: Dict[tuple[int | None, str, str], float] = {}
# Trade exits have their own short critical section so a fast quote monitor
# cannot race the full alert scan while both update the JSON trade store.
_trade_exit_lock = asyncio.Lock()
_fast_exit_lock = asyncio.Lock()
_lifecycle_notification_lock = asyncio.Lock()
# Early-entry watch state is separate from confirmed trade locks.  A
# provisional alert must never claim a timeframe or create an active trade.
_forming_alert_sent: Dict[str, str] = {}
_forming_alert_last_sent: Dict[str, float] = {}
_forming_alert_message_ids: Dict[str, Dict[str, int]] = {}
FORMING_ALERT_RETRY_SECONDS = 15 * 60
# Post-SL cooldown — after a loss, block re-entry on that TF for 2 candle periods.
# Prevents the bot spamming re-entries every 15s in volatile/choppy conditions.
# Structure: { "M15": <timestamp when cooldown expires> }
_sl_cooldown_until: Dict[str, float] = {}
# Cooldown = 2 candle periods per timeframe
_SL_COOLDOWN_CANDLES = 2
# After a trade reaches its final target (TP3), wait before accepting another
# entry on that timeframe so the next signal is based on a fresh market read.
_tp_cooldown_until: Dict[str, float] = {}
_TP_COOLDOWN_SECONDS = 10 * 60
# Explicit post-TP reanalysis lifecycle. Keys are legacy timeframes in
# single-mode and stream-qualified keys in combined mode.
_tp_reanalysis_until: Dict[str, float] = {}
_tp_reanalysis_start_sent: Dict[str, bool] = {}
# Track which reminder milestones have been sent per trade.
# Structure: { "trade_id": {"entry", "update_2x", "update_6x"} }
_reminded_trade_ids: Dict[str, Set[str]] = {}
ANALYSIS_SCAN_EARLY_TOLERANCE_SECONDS = 0.25

# Reminder milestones are calculated from the trade's own timeframe below.
# The scheduler runs every 10 minutes, so each milestone has a window wide
# enough to be caught without making a faster timeframe dictate reminders for
# slower trades.
_TF_PERIOD_SECONDS = {
    "M1":  60,
    "M3":  3 * 60,
    "M5":  5 * 60,
    "M15": 15 * 60,
    "M30": 30 * 60,
    "H1":  60 * 60,
    "H4": 4 * 60 * 60,
    "D1": 24 * 60 * 60,
    "W1": 7 * 24 * 60 * 60,
    "MN1": 30 * 24 * 60 * 60,
}
_DEFAULT_TF_PERIOD_SECONDS = 60 * 60


def _reminder_milestones(tf: str) -> list[tuple[str, int, int, bool]]:
    """Return reminder windows scaled to the trade's candle timeframe.

    The first reminder is a missed-entry nudge after roughly one candle. The
    later reminders are status updates after roughly 2.5 and 6 candle
    periods. Windows overlap neither each other nor the 10-minute scheduler
    cadence, so an H1 trade cannot receive the M15-style early nudge.
    """
    period = _TF_PERIOD_SECONDS.get(tf, _DEFAULT_TF_PERIOD_SECONDS)
    first_min = period
    first_max = int(period * 1.5)
    second_min = int(period * 2.5)
    second_max = int(period * 3.5)
    third_min = int(period * 6)
    third_max = int(period * 7)
    # The reminder job runs every 10 minutes, so bounded windows can expire
    # between runs (especially for M1/M3/M5).  max_age is retained in the
    # tuple shape for callers, but reminders are now due-based after min_age.
    return [
        ("entry", first_min, 0, True),
        ("update_2x", second_min, 0, False),
        ("update_6x", third_min, 0, False),
    ]


def _safe_float(value, default: float = 0.0) -> float:
    """Parse persisted numeric fields without aborting a notification pass."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def get_scan_timeframes(account_id: int | None = None) -> list[str]:
    """Return the user's selected timeframe for automatic alert scanning.

    Reports can still request every timeframe in a mode, but background alerts
    must honor the timeframe selected in Settings instead of silently scanning
    M5 whenever Scalp mode is active.
    """
    if account_id is None:
        return [get_mode_config().preferred_timeframe]
    return [timeframe for _, timeframe, _ in get_monitoring_streams(account_id)]


def _alert_stream_specs(account_id: int | None = None) -> list[tuple[str, str, str, str]]:
    """Return (label, timeframe, engine mode, state key) for alert streams."""
    if account_id is None:
        cfg = get_mode_config()
        mode = getattr(cfg, "name", "intraday")
        timeframe = get_scan_timeframes()[0]
        return [(mode.upper(), timeframe, mode, timeframe)]
    combined = get_user_mode(account_id) == COMBINED_MODE
    return [
        (
            label,
            timeframe,
            engine_mode,
            # Keep the existing single-mode state namespace unchanged. The
            # combined mode is the only mode with two independent streams,
            # so only it needs a stream-qualified key.
            (
                f"{'scalp' if engine_mode == 'scalp' else 'interval'}:{timeframe}"
                if combined
                else timeframe
            ),
        )
        for label, timeframe, engine_mode in get_monitoring_streams(account_id)
    ]


def _trade_state_key(trade: dict, combined: bool = False) -> str:
    """Namespace combined locks by stream while preserving legacy keys."""
    timeframe = str(trade.get("timeframe") or "")
    if not combined:
        return timeframe
    mode = str(trade.get("mode") or "")
    stream = "scalp" if mode == "scalp" else "interval"
    return f"{stream}:{timeframe}"


def _due_analysis_streams(
    scan_specs: list[tuple[str, str, str, str]],
    account_id: int | None,
    now: float | None = None,
) -> list[tuple[str, str, str, str]]:
    """Select only streams whose own mode-specific analysis interval elapsed."""
    now = time.monotonic() if now is None else float(now)
    due = []
    for spec in scan_specs:
        _label, _timeframe, engine_mode, state_key = spec
        mode_cfg = MODES.get(engine_mode)
        if mode_cfg is None:
            logger.error(
                "Skipping alert analysis for unknown stream mode %r.",
                engine_mode,
            )
            continue
        interval = max(
            1, int(getattr(mode_cfg, "analysis_scan_interval_seconds", 15))
        )
        scan_key = (account_id, engine_mode, state_key)
        last_scan = _last_analysis_scan_at.get(scan_key)
        if (
            last_scan is None
            or now - last_scan >= interval - ANALYSIS_SCAN_EARLY_TOLERANCE_SECONDS
        ):
            due.append(spec)
            _last_analysis_scan_at[scan_key] = now
    return due


def _raw_timeframe(state_key: str) -> str:
    """Return the candle timeframe from either a legacy or combined state key."""
    if ":" in state_key:
        return state_key.split(":", 1)[1]
    return state_key


def _stream_alert_label(mode: str | None) -> str:
    """Return the user-facing label for a trade's originating strategy."""
    mode = str(mode or "").lower()
    if mode == "scalp":
        return "SCALP"
    if mode == "intraday":
        return "INTRA-HOUR"
    return ""


def _balanced_early_direction(a, analysis_mode: str) -> str:
    """Return the simple framework's developing opportunity direction.

    Early alerts are now based on the same EMA/RSI/ATR analysis as confirmed
    alerts.  They are intentionally provisional and never create a trade.
    """
    if getattr(a, "is_simulated", False):
        return ""
    status = getattr(a, "signal_status", None)
    if status in {"EARLY ENTRY", "DEVELOPING", "MISSED"}:
        direction = str(getattr(a, "early_direction", "") or "").upper()
        return direction if direction in ("BUY", "SELL") else ""

    # Compatibility for older notification fixtures and API clients that do
    # not yet populate the new status fields.  Live MarketAnalysis objects
    # always have signal_status, so the former institutional gate cannot run
    # on the production path.
    if status is None and analysis_mode == "scalp":
        report = getattr(a, "institutional_report", {}) or {}
        if (
            report.get("data_quality", "REAL_OHLCV") == "REAL_OHLCV"
            and _safe_float(getattr(a, "rr_ratio", 0.0)) >= 1.5
        ):
            direction = str(
                getattr(a, "legacy_direction", "")
                or getattr(a, "directional_indication", "")
                or report.get("legacy", {}).get("direction", "")
            ).upper()
            if direction in ("BUY", "SELL"):
                return direction
    return ""


def _combined_timeframes_from_state(value: str) -> dict[str, str]:
    """Parse the persisted combined-mode timeframe summary."""
    result = {}
    for part in str(value or "").split("|"):
        stream, separator, timeframe = part.partition("=")
        if separator and stream in {"scalp", "interval"} and timeframe:
            result[stream] = timeframe
    return result


# Time-based cooldowns removed — alerts fire on every genuine direction change.
# A "new entry" is defined as: the timeframe's signal flipped away (e.g. SELL→WAIT)
# and then came back (WAIT→SELL), or is firing for the first time.
# This means no missed entries due to arbitrary timers.
TF_SIGNAL_COOLDOWNS: Dict[str, int] = {}

# Maximum age a signal lock is held before auto-expiring.
# Prevents a missed TP/SL detection from permanently blocking future signals.
SIGNAL_LOCK_MAX_AGE = 12 * 3600  # 12 hours

# Tracks the last momentum-shift direction warned per TF — avoids re-sending
# the same warning every 15s while the opposing trade is still open.
# Cleared when the open trade closes so the next shift warns fresh.
# Structure: { "M15": "SELL", "H1": "BUY", ... }
_momentum_shift_warned: Dict[str, str] = {}
_momentum_shift_message_ids: Dict[str, int] = {}

# Confluence alert — fires ONE grouped card when this many TFs agree.
# Below this threshold each TF fires its own individual card.
CONFLUENCE_MIN_TFS = 3

# Higher timeframes used to determine the master trend bias.
# Lower-TF signals that disagree with this bias are suppressed.
HTF_ANCHOR = ["H4"]   # legacy export; mode-aware scans use the engine's HTF map

# File that persists signal state across bot restarts
SIGNAL_STATE_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "signal_state.json")

# ── Market open/close transition tracking ─────────────────────────────────────
_prev_market_open: Optional[bool] = None
_open_notif_sent_at: float  = 0.0
_close_notif_sent_at: float = 0.0
NOTIF_COOLDOWN = 30 * 60
_signal_state_mode: str = ""
_signal_state_timeframe: str = ""


@dataclass
class AccountAlertState:
    """All alert locks and reminder state for one Telegram account."""

    active_signal: Dict[str, str] = field(default_factory=dict)
    closed_signal: Dict[str, str] = field(default_factory=dict)
    tf_last_fired: Dict[str, float] = field(default_factory=dict)
    pending_signal: Dict[str, str] = field(default_factory=dict)
    sl_cooldown_until: Dict[str, float] = field(default_factory=dict)
    tp_cooldown_until: Dict[str, float] = field(default_factory=dict)
    tp_reanalysis_until: Dict[str, float] = field(default_factory=dict)
    tp_reanalysis_start_sent: Dict[str, bool] = field(default_factory=dict)
    momentum_shift_warned: Dict[str, str] = field(default_factory=dict)
    momentum_shift_message_ids: Dict[str, int] = field(default_factory=dict)
    forming_alert_sent: Dict[str, str] = field(default_factory=dict)
    forming_alert_last_sent: Dict[str, float] = field(default_factory=dict)
    forming_alert_message_ids: Dict[str, Dict[str, int]] = field(default_factory=dict)
    reminded_trade_ids: Dict[str, Set[str]] = field(default_factory=dict)
    mode: str = ""
    timeframe: str = ""


def _state_from_record(record: dict) -> AccountAlertState:
    """Deserialize one account's state without sharing mutable containers."""
    if not isinstance(record, dict):
        return AccountAlertState()
    reminded = record.get("reminded_trade_ids", {})
    return AccountAlertState(
        active_signal=dict(record.get("active_signal") or {}),
        closed_signal=dict(record.get("closed_signal") or {}),
        tf_last_fired=dict(record.get("last_fired") or {}),
        pending_signal=dict(record.get("pending_signal") or {}),
        sl_cooldown_until=dict(record.get("sl_cooldown_until") or {}),
        tp_cooldown_until=dict(record.get("tp_cooldown_until") or {}),
        tp_reanalysis_until=dict(record.get("tp_reanalysis_until") or {}),
        tp_reanalysis_start_sent={
            str(key): bool(value)
            for key, value in (record.get("tp_reanalysis_start_sent") or {}).items()
        },
        momentum_shift_warned=dict(record.get("momentum_shift_warned") or {}),
        momentum_shift_message_ids=dict(
            record.get("momentum_shift_message_ids") or {}
        ),
        forming_alert_sent=dict(record.get("forming_alert_sent") or {}),
        forming_alert_last_sent=dict(record.get("forming_alert_last_sent") or {}),
        forming_alert_message_ids={
            str(key): dict(value or {})
            for key, value in (record.get("forming_alert_message_ids") or {}).items()
            if isinstance(value, dict)
        },
        reminded_trade_ids={
            str(trade_id): set(milestones or [])
            for trade_id, milestones in reminded.items()
        } if isinstance(reminded, dict) else {},
        mode=str(record.get("mode") or ""),
        timeframe=str(record.get("timeframe") or ""),
    )


def _state_record(state: AccountAlertState) -> dict:
    return {
        "mode": state.mode,
        "timeframe": state.timeframe,
        "active_signal": state.active_signal,
        "closed_signal": state.closed_signal,
        "last_fired": state.tf_last_fired,
        "pending_signal": state.pending_signal,
        "sl_cooldown_until": state.sl_cooldown_until,
        "tp_cooldown_until": state.tp_cooldown_until,
        "tp_reanalysis_until": state.tp_reanalysis_until,
        "tp_reanalysis_start_sent": state.tp_reanalysis_start_sent,
        "momentum_shift_warned": state.momentum_shift_warned,
        "momentum_shift_message_ids": state.momentum_shift_message_ids,
        "forming_alert_sent": state.forming_alert_sent,
        "forming_alert_last_sent": state.forming_alert_last_sent,
        "forming_alert_message_ids": state.forming_alert_message_ids,
        "reminded_trade_ids": {
            trade_id: sorted(milestones)
            for trade_id, milestones in state.reminded_trade_ids.items()
        },
    }


def _load_account_state(account_id: int) -> AccountAlertState:
    """Load only the state namespace owned by one Telegram account."""
    try:
        with open(SIGNAL_STATE_PATH) as f:
            payload = json.load(f)
        accounts = payload.get("accounts", {}) if isinstance(payload, dict) else {}
        return _state_from_record(accounts.get(str(int(account_id)), {}))
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return AccountAlertState()


def _clear_orphaned_pending_claims(
    pending_signal: Dict[str, str],
    account_id: int | None = None,
    state: AccountAlertState | None = None,
) -> None:
    """Release claims left behind by a crashed or restarted scan.

    ``pending_signal`` prevents duplicate delivery during one serialized scan,
    but it is not a durable position lock. If the process exits after the
    claim is persisted and before the delivery cleanup runs, retaining it would
    suppress that direction forever. Production scans are serialized by
    ``_scan_lock``, so claims present at the beginning of a new scan are
    necessarily orphaned and safe to retry.
    """
    if not pending_signal:
        return
    orphaned = dict(pending_signal)
    pending_signal.clear()
    logger.warning(
        "Cleared orphaned pending alert claims for account %s: %s",
        account_id if account_id is not None else "legacy",
        orphaned,
    )
    if account_id is not None and state is not None:
        _save_signal_state(account_id, state)


def _save_account_state(account_id: int, state: AccountAlertState) -> None:
    """Persist one account namespace while preserving other accounts."""
    os.makedirs(os.path.dirname(SIGNAL_STATE_PATH), exist_ok=True)
    try:
        try:
            with open(SIGNAL_STATE_PATH) as f:
                payload = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        accounts = payload.get("accounts")
        if not isinstance(accounts, dict):
            accounts = {}
        accounts[str(int(account_id))] = _state_record(state)
        payload["accounts"] = accounts
        # Remove the old global namespace so it can never be consumed as a
        # user's state after an upgrade.
        for key in ("mode", "timeframe", "active_signal", "last_fired"):
            payload.pop(key, None)
        with open(SIGNAL_STATE_PATH, "w") as f:
            json.dump(payload, f, indent=2)
    except Exception as e:
        logger.warning("Could not save alert state for account %s: %s", account_id, e)


def _is_authorized(chat_id: int) -> bool:
    """All users are authorized — no access restrictions."""
    return True


def _load() -> Set[int]:
    try:
        with open(DATA_PATH, "r") as f:
            return set(json.load(f).get("subscribers", []))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def _load_market_health_state() -> dict:
    try:
        with open(MARKET_HEALTH_STATE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
        return state if isinstance(state, dict) else {"chats": {}}
    except (OSError, json.JSONDecodeError):
        return {"chats": {}}


def _save_market_health_state(state: dict) -> None:
    temporary_path = f"{MARKET_HEALTH_STATE_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(MARKET_HEALTH_STATE_PATH), exist_ok=True)
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)
        os.replace(temporary_path, MARKET_HEALTH_STATE_PATH)
    except OSError as error:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        logger.warning(
            "Could not save market-data alert state (%s).", type(error).__name__
        )


async def _notify_market_health_transition(
    bot,
    subscribers: Set[int],
    key: str,
    *,
    unavailable: bool,
    warning_text: str,
    recovery_text: str,
) -> None:
    """Send one health warning/recovery per chat and outage transition."""
    desired_state = "unavailable" if unavailable else "available"
    async with _market_health_notification_lock:
        payload = _load_market_health_state()
        chats = payload.setdefault("chats", {})
        if not isinstance(chats, dict):
            chats = payload["chats"] = {}
        for chat_id in sorted(subscribers):
            chat_key = str(chat_id)
            chat_state = chats.setdefault(chat_key, {})
            if not isinstance(chat_state, dict):
                chat_state = chats[chat_key] = {}
            previous_state = chat_state.get(key)
            if previous_state == desired_state:
                continue
            if not unavailable and previous_state != "unavailable":
                chat_state[key] = "available"
                _save_market_health_state(payload)
                continue
            last_attempt = float(chat_state.get(f"{key}_last_attempt", 0) or 0)
            if time.time() - last_attempt < _MARKET_HEALTH_RETRY_SECONDS:
                continue
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=warning_text if unavailable else recovery_text,
                )
            except Exception as error:
                chat_state[f"{key}_last_attempt"] = time.time()
                _save_market_health_state(payload)
                logger.warning(
                    "Market-data health alert delivery failed (%s).",
                    type(error).__name__,
                )
                continue
            chat_state[key] = desired_state
            chat_state.pop(f"{key}_last_attempt", None)
            _save_market_health_state(payload)


async def _notify_twelve_data_health(bot, subscribers: Set[int]) -> None:
    """Report exhausted quota or a sustained candle-feed outage once per event."""
    snapshot = market_data.get_twelve_data_health_snapshot()
    if snapshot["status"] == "quota_exhausted":
        if snapshot.get("provider_quota_exhausted"):
            details = (
                "Twelve Data reported that its available daily credits are "
                "exhausted, so the bot has stopped retrying this feed for today."
            )
        elif snapshot.get("state_error"):
            details = (
                "The local usage ledger could not be read safely, so the bot "
                "has stopped Twelve Data requests rather than risk exceeding "
                "the free quota."
            )
        else:
            details = (
                f"The bot's safety cap is reached "
                f"({snapshot['requests_today']}/{snapshot['daily_limit']} "
                "requests; the free plan allows 800/day)."
            )
        by_group = snapshot.get("requests_by_group", {})
        if by_group:
            breakdown = ", ".join(
                f"{name}: {count}"
                for name, count in sorted(by_group.items())
            )
            details += f"\nToday's reserved requests by candle group: {breakdown}."
        warning = (
            f"⚠️ Twelve Data candle requests are paused. {details}\n"
            "Fresh cached candles may be reused only while they pass the "
            "existing freshness checks; once stale, new-entry analysis fails "
            "closed until the UTC daily reset. Open-trade price checks continue "
            "independently through Swissquote. If that live quote is unavailable, "
            "you will receive a separate warning."
        )
        await _notify_market_health_transition(
            bot,
            subscribers,
            "twelve_data_quota",
            unavailable=True,
            warning_text=warning,
            recovery_text=(
                "✅ Twelve Data's daily request budget is available again. "
                "Candle analysis resumes only after fresh data passes the "
                "existing validation checks."
            ),
        )
        return

    await _notify_market_health_transition(
        bot,
        subscribers,
        "twelve_data_quota",
        unavailable=False,
        warning_text="",
        recovery_text=(
            "✅ Twelve Data's daily request budget is available again. "
            "Candle analysis resumes only after fresh data passes the "
            "existing validation checks."
        ),
    )

    feed_status = snapshot.get("status")
    if feed_status == "unknown":
        return
    if feed_status in {"unavailable", "temporarily_unavailable"}:
        age = max(0.0, time.time() - float(snapshot.get("updated_at", 0) or 0))
        if age < 30:
            return
        await _notify_market_health_transition(
            bot,
            subscribers,
            "twelve_data_candles",
            unavailable=True,
            warning_text=(
                "⚠️ Fresh Twelve Data candles are currently unavailable. "
                "New-entry analysis will not use stale or simulated candles. "
                "Open-trade price checks still use Swissquote."
            ),
            recovery_text=(
                "✅ Fresh Twelve Data candles are available again and have "
                "passed the bot's existing validation checks."
            ),
        )
    elif feed_status == "available":
        await _notify_market_health_transition(
            bot,
            subscribers,
            "twelve_data_candles",
            unavailable=False,
            warning_text="",
            recovery_text=(
                "✅ Fresh Twelve Data candles are available again and have "
                "passed the bot's existing validation checks."
            ),
        )


async def _notify_spot_quote_health(
    bot, subscribers: Set[int], *, available: bool
) -> None:
    await _notify_market_health_transition(
        bot,
        subscribers,
        "swissquote_live_price",
        unavailable=not available,
        warning_text=(
            "⚠️ Fresh Swissquote XAU/USD price data is unavailable. The bot "
            "will not use a stale quote for open-trade checks or new entry "
            "decisions. Open-trade TP/SL checks resume when a fresh quote returns."
        ),
        recovery_text=(
            "✅ Fresh Swissquote XAU/USD price data is available again. "
            "Live open-trade checks have resumed."
        ),
    )


def _load_disabled() -> Set[int]:
    """Load chats that explicitly opted out of automatic alerts."""
    try:
        with open(DATA_PATH, "r") as f:
            return set(json.load(f).get("disabled", []))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def _save(subs: Set[int], disabled: Optional[Set[int]] = None) -> None:
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    if disabled is None:
        disabled = _load_disabled()
    with open(DATA_PATH, "w") as f:
        json.dump(
            {
                "subscribers": sorted(subs),
                "disabled": sorted(disabled),
            },
            f,
        )


def _remove_dead_subscribers(dead: Set[int]) -> None:
    """Remove failed chats without replacing the other accounts' list."""
    if not dead:
        return
    current = _load()
    current.difference_update(dead)
    _save(current)


def register_user(chat_id: int) -> None:
    """Register a user for alert broadcasts."""
    users = _load()
    disabled = _load_disabled()
    disabled.discard(chat_id)
    if chat_id not in users:
        users.add(chat_id)
        _save(users, disabled)
        logger.info(f"User registered for alerts: {chat_id}")
    elif chat_id in disabled:
        _save(users, disabled)


def unregister_user(chat_id: int) -> None:
    """Disable alert broadcasts for a chat without deleting any trade history."""
    users = _load()
    disabled = _load_disabled()
    disabled.add(chat_id)
    if chat_id in users:
        users.remove(chat_id)
    _save(users, disabled)
    logger.info(f"User unsubscribed from alerts: {chat_id}")


def is_registered(chat_id: int) -> bool:
    """Return whether a chat is currently subscribed to automatic alerts."""
    return chat_id in _load()


def is_alerts_disabled(chat_id: int) -> bool:
    """Return whether a chat explicitly opted out of automatic alerts."""
    return chat_id in _load_disabled()


def user_count() -> int:
    return len(_load())


def _load_signal_state() -> None:
    """Load persisted signal state from disk — survives bot restarts."""
    global _active_signal, _tf_last_fired, _signal_state_mode, _signal_state_timeframe
    try:
        with open(SIGNAL_STATE_PATH) as f:
            s = json.load(f)
            _active_signal = s.get("active_signal", {})
            _tf_last_fired = s.get("last_fired", {})
            _signal_state_mode = s.get("mode", "")
            _signal_state_timeframe = s.get("timeframe", "")
            logger.info(f"Signal state loaded: {_active_signal}")
    except FileNotFoundError:
        pass  # Normal on first run
    except json.JSONDecodeError as e:
        logger.warning(f"Signal state file corrupted ({e}) — starting fresh.")


def _save_signal_state(
    account_id: int | None = None, state: AccountAlertState | None = None
) -> None:
    """Write one account's signal state to disk."""
    if account_id is None or state is None:
        return
    _save_account_state(account_id, state)


def _sync_mode_state(
    account_id: int | None = None, state: AccountAlertState | None = None
) -> None:
    """Clear signal locks when the strategy mode or timeframe changes.

    Open trades remain in the tracker and continue to receive TP/SL checks;
    only entry locks and stream-specific alert state are mode/timeframe-specific.
    """
    global _signal_state_mode, _signal_state_timeframe
    if account_id is None or state is None:
        # Compatibility path for older unit tests; production scans always
        # provide an explicit account state.
        active_mode = get_mode_config().name
        active_timeframe = get_mode_config().preferred_timeframe
        previous_mode = _signal_state_mode
        previous_timeframe = _signal_state_timeframe
        active_signal = _active_signal
        closed_signal = _closed_signal
        tf_last_fired = _tf_last_fired
        momentum_shift_warned = _momentum_shift_warned
        sl_cooldown_until = _sl_cooldown_until
        tp_cooldown_until = _tp_cooldown_until
        tp_reanalysis_until = _tp_reanalysis_until
        tp_reanalysis_start_sent = _tp_reanalysis_start_sent
    else:
        active_mode = get_user_mode(account_id)
        if get_user_mode(account_id) == COMBINED_MODE:
            combined = get_combined_timeframes(account_id)
            active_timeframe = (
                f"scalp={combined['scalp']}|interval={combined['interval']}"
            )
        else:
            active_timeframe = get_user_timeframe(account_id)
        previous_mode = state.mode
        previous_timeframe = state.timeframe
        active_signal = state.active_signal
        closed_signal = state.closed_signal
        tf_last_fired = state.tf_last_fired
        momentum_shift_warned = state.momentum_shift_warned
        sl_cooldown_until = state.sl_cooldown_until
        tp_cooldown_until = state.tp_cooldown_until
        tp_reanalysis_until = state.tp_reanalysis_until
        tp_reanalysis_start_sent = state.tp_reanalysis_start_sent
    settings_changed = (
        previous_mode
        and (
            previous_mode != active_mode
            or previous_timeframe != active_timeframe
        )
    )
    if settings_changed:
        # A combined-mode timeframe change belongs to one engine only. Keep
        # the other engine's signal locks and cooldowns alive.
        changed_streams = set()
        if previous_mode == active_mode == COMBINED_MODE:
            before = _combined_timeframes_from_state(previous_timeframe)
            after = _combined_timeframes_from_state(active_timeframe)
            if before and after:
                changed_streams = {
                    stream for stream in ("scalp", "interval")
                    if before.get(stream) != after.get(stream)
                }

        if changed_streams:
            logger.info(
                f"Combined timeframe settings changed "
                f"{previous_timeframe} → {active_timeframe}; "
                f"clearing only {', '.join(sorted(changed_streams))} stream state."
            )
            prefixes = tuple(f"{stream}:" for stream in changed_streams)
            for mapping in (
                active_signal,
                closed_signal,
                tf_last_fired,
                state.pending_signal if state is not None else _pending_signal,
                momentum_shift_warned,
                sl_cooldown_until,
                tp_cooldown_until,
                tp_reanalysis_until,
                tp_reanalysis_start_sent,
            ):
                for key in list(mapping):
                    if key.startswith(prefixes):
                        mapping.pop(key, None)
        else:
            logger.info(
                f"Analysis settings changed "
                f"{previous_mode}/{previous_timeframe} → "
                f"{active_mode}/{active_timeframe}; clearing stale entry locks."
            )
            active_signal.clear()
            closed_signal.clear()
            tf_last_fired.clear()
            momentum_shift_warned.clear()
            sl_cooldown_until.clear()
            tp_cooldown_until.clear()
            tp_reanalysis_until.clear()
            tp_reanalysis_start_sent.clear()
    if (
        previous_mode != active_mode
        or previous_timeframe != active_timeframe
    ):
        if state is not None:
            state.mode = active_mode
            state.timeframe = active_timeframe
            _save_signal_state(account_id, state)
        else:
            _signal_state_mode = active_mode
            _signal_state_timeframe = active_timeframe
            _save_signal_state()


def _should_send(
    tf: str,
    action: str,
    state: AccountAlertState | None = None,
    account_id: int | None = None,
) -> bool:
    """
    Fire alert whenever the direction is new for this TF.
    Same direction = same trade still open, no re-alert until it resets.
    Resets happen when: signal flips to WAIT/opposite, or trade closes.
    Also auto-clears locks older than SIGNAL_LOCK_MAX_AGE to prevent
    a missed TP/SL detection from permanently suppressing future signals.
    Post-SL cooldown: after a loss, block re-entry for 2 candle periods.
    """
    # ── Post-SL cooldown check ─────────────────────────────────────────────────
    sl_cooldown_until = state.sl_cooldown_until if state else _sl_cooldown_until
    tp_cooldown_until = state.tp_cooldown_until if state else _tp_cooldown_until
    tp_reanalysis_until = (
        state.tp_reanalysis_until if state else _tp_reanalysis_until
    )
    tp_reanalysis_start_sent = (
        state.tp_reanalysis_start_sent
        if state
        else _tp_reanalysis_start_sent
    )
    pending_signal = state.pending_signal if state else _pending_signal
    active_signal = state.active_signal if state else _active_signal
    closed_signal = state.closed_signal if state else _closed_signal
    combined_stream_mode = None
    if account_id is not None and get_user_mode(account_id) == COMBINED_MODE:
        stream_name = tf.split(":", 1)[0] if ":" in tf else ""
        combined_stream_mode = {
            "scalp": "scalp",
            "interval": "intraday",
            "intra-hour": "intraday",
        }.get(stream_name)
    cooldown_until = sl_cooldown_until.get(tf, 0.0)
    if time.time() < cooldown_until:
        remaining = int((cooldown_until - time.time()) // 60)
        logger.info(f"[{tf}] Post-SL cooldown active — {remaining}m remaining. Skipping {action}.")
        return False

    reanalysis_until = tp_reanalysis_until.get(tf, 0.0)
    if reanalysis_until:
        if time.time() < reanalysis_until:
            logger.info(
                f"[{tf}] Post-TP reanalysis active — waiting for fresh analysis."
            )
            return False
        # Production scans send the completion notice before reaching this
        # point. Keep direct/legacy callers compatible if they arrive here
        # after the persisted window has elapsed (including state written
        # before start-notification tracking existed).
        tp_reanalysis_until.pop(tf, None)
        tp_reanalysis_start_sent.pop(tf, None)

    tp_cooldown = tp_cooldown_until.get(tf, 0.0)
    if time.time() < tp_cooldown:
        remaining = max(1, int((tp_cooldown - time.time() + 59) // 60))
        logger.info(
            f"[{tf}] Post-TP3 cooldown active — {remaining}m remaining. "
            f"Skipping {action} while the market is re-analyzed."
        )
        return False
    if tp_cooldown:
        tp_cooldown_until.pop(tf, None)
        # A final-target cooldown is the deliberate re-arm boundary.  Once
        # the fresh-analysis window has elapsed, the same direction may fire
        # again if it is still a valid setup.
        if closed_signal.get(tf) == action:
            closed_signal.pop(tf, None)

    if tf in pending_signal:
        logger.info(
            f"[{tf}] Suppressed — {action} is already being delivered "
            f"({pending_signal[tf]} claim in progress)."
        )
        return False

    # A terminal trade should not be reopened by the same unchanged signal.
    # Require a direction change to re-arm this timeframe.
    closed_direction = closed_signal.get(tf)
    if closed_direction == action:
        # Migrate the lock format used before the persisted TP3 cooldown was
        # introduced.  Those records have no tp_cooldown_until entry and would
        # otherwise block the same direction forever after a completed TP3.
        legacy_tp3_ready = any(
            t.get("timeframe") == tf
            and t.get("direction") == action
            and t.get("status") == "tp3_hit"
            and (
                combined_stream_mode is None
                or t.get("mode") == combined_stream_mode
            )
            and time.time() - _safe_float(t.get("closed_at")) >= _TP_COOLDOWN_SECONDS
            for t in trade_tracker.get_all_trades(account_id)
        )
        if not tp_cooldown and legacy_tp3_ready:
            closed_signal.pop(tf, None)
            logger.info(
                f"[{tf}] Cleared legacy post-TP3 lock after the "
                f"{_TP_COOLDOWN_SECONDS // 60}m re-analysis window."
            )
            closed_direction = None
        else:
            logger.info(
                f"[{tf}] Suppressed — previous {action} trade closed; "
                "waiting for a direction change before re-entry."
            )
            return False
    if closed_direction and closed_direction != action:
        closed_signal.pop(tf, None)

    # A persisted signal lock is not enough to prove that the old plan closed.
    # A same-direction signal is suppressed while its plan is active.  An
    # opposite-direction signal is intentionally allowed through to _process:
    # that path sends the user a momentum-shift warning instead of silently
    # dropping the change in bias.  It must not open a second trade.
    # The no-account path is retained only for legacy maintenance/test callers.
    # It has no ownership context, so consulting every persisted account here
    # can suppress an otherwise independent legacy signal because another
    # account happens to have the same timeframe open. Production scans always
    # pass the owning account ID.
    active_trade = None
    if account_id is not None:
        active_trade = next(
            (
                t for t in trade_tracker.get_all_trades(account_id)
                if trade_tracker.is_active_trade(t)
                and t.get("timeframe") == tf
                and (
                    combined_stream_mode is None
                    or t.get("mode") == combined_stream_mode
                )
            ),
            None,
        )
    if active_trade:
        if active_trade.get("direction") == action:
            logger.info(
                f"[{tf}] Suppressed — active {action} trade "
                f"{active_trade.get('id')} still owns this timeframe."
            )
            return False
        logger.info(
            f"[{tf}] Opposite signal {action} detected while "
            f"{active_trade.get('direction')} trade is active — warning path."
        )
        return True

    prev = active_signal.get(tf)
    if prev == action:
        last_fired = (state.tf_last_fired if state else _tf_last_fired).get(
            tf, 0.0
        )
        age = time.time() - last_fired
        if age > SIGNAL_LOCK_MAX_AGE:
            logger.warning(
                f"[{tf}] Signal lock expired after {age / 3600:.1f}h — "
                f"auto-clearing stale {prev} lock so next entry fires freely."
            )
            active_signal.pop(tf, None)
            (state.tf_last_fired if state else _tf_last_fired).pop(tf, None)
            return True
        logger.info(f"[{tf}] Suppressed — {action} already active on this TF (same trade).")
        return False
    return True


def clear_signal_lock(
    tf: str,
    after_sl: bool = False,
    after_tp: bool = False,
    state: AccountAlertState | None = None,
    account_id: int | None = None,
) -> Optional[float]:
    """Call after a trade closes so the next signal on this timeframe is gated.

    after_sl=True: apply a 2-candle cooldown before allowing re-entry.
    after_tp=True: apply a fixed 10-minute cooldown after the final target.
    This prevents the bot spamming re-entries every 15s after a quick SL hit
    in volatile/choppy conditions.

    Returns the cooldown deadline when a cooldown was started.
    """
    active_signal = state.active_signal if state else _active_signal
    closed_signal = state.closed_signal if state else _closed_signal
    pending_signal = state.pending_signal if state else _pending_signal
    tf_last_fired = state.tf_last_fired if state else _tf_last_fired
    momentum_shift_warned = state.momentum_shift_warned if state else _momentum_shift_warned
    sl_cooldown_until = state.sl_cooldown_until if state else _sl_cooldown_until
    tp_cooldown_until = state.tp_cooldown_until if state else _tp_cooldown_until
    tp_reanalysis_until = (
        state.tp_reanalysis_until if state else _tp_reanalysis_until
    )
    tp_reanalysis_start_sent = (
        state.tp_reanalysis_start_sent
        if state
        else _tp_reanalysis_start_sent
    )
    last_direction = active_signal.get(tf)
    active_signal.pop(tf, None)
    pending_signal.pop(tf, None)
    if last_direction:
        closed_signal[tf] = last_direction
        tf_last_fired[tf] = time.time()
    else:
        tf_last_fired.pop(tf, None)
    # Clear momentum-shift warning state so the next shift warns fresh
    momentum_shift_warned.pop(tf, None)
    if after_sl:
        # Combined-mode locks are stream-qualified (for example, scalp:M5)
        # but cooldown duration must use the original candle timeframe.
        timeframe = _raw_timeframe(tf)
        period = _TF_PERIOD_SECONDS.get(timeframe, _DEFAULT_TF_PERIOD_SECONDS)
        cooldown = _SL_COOLDOWN_CANDLES * period
        cooldown_until = time.time() + cooldown
        sl_cooldown_until[tf] = cooldown_until
        logger.info(
            f"[{tf}] Signal lock cleared after SL — "
            f"post-SL cooldown {cooldown // 60:.0f}m before next entry."
        )
    elif after_tp:
        sl_cooldown_until.pop(tf, None)
        cooldown_until = time.time() + _TP_COOLDOWN_SECONDS
        tp_cooldown_until[tf] = cooldown_until
        tp_reanalysis_until[tf] = cooldown_until
        tp_reanalysis_start_sent[tf] = False
        logger.info(
            f"[{tf}] Signal lock cleared after TP3 — "
            f"post-TP3 cooldown {_TP_COOLDOWN_SECONDS // 60}m before next entry."
        )
    else:
        sl_cooldown_until.pop(tf, None)
        tp_cooldown_until.pop(tf, None)
        tp_reanalysis_until.pop(tf, None)
        tp_reanalysis_start_sent.pop(tf, None)
        logger.info(
            f"[{tf}] Signal lock cleared — waiting for a direction change "
            "before re-entry."
        )
    _save_signal_state(account_id, state)
    return cooldown_until if (after_sl or after_tp) else None


async def _advance_tp_reanalysis(
    bot,
    subs: Set[int],
    state_key: str,
    tf: str,
    stream_label: str,
    state: AccountAlertState | None = None,
    account_id: int | None = None,
) -> bool:
    """Advance one stream's post-TP lifecycle and return entry readiness.

    The market is still analyzed while this returns False, but the caller must
    suppress every actionable signal until the start notice is delivered and
    the completion notice is delivered after the ten-minute window.
    """
    reanalysis_until = (
        state.tp_reanalysis_until if state else _tp_reanalysis_until
    )
    start_sent = (
        state.tp_reanalysis_start_sent
        if state
        else _tp_reanalysis_start_sent
    )
    deadline = _safe_float(reanalysis_until.get(state_key))
    if deadline <= 0:
        return True

    label_prefix = f"{stream_label} ALERT  |  " if stream_label else ""
    if not start_sent.get(state_key, False):
        text = (
            f"<pre>{label_prefix}🔄 ALL TP HIT\n"
            f"{'─' * 34}\n"
            "Previous trade completed successfully.\n"
            "⏳ Reanalyzing the market for 10 minutes...\n"
            "The bot will wait for fresh market conditions\n"
            "before looking for the next entry.\n"
            f"{'─' * 34}</pre>"
        )
        dead, delivered = await _broadcast_text(
            bot, subs, text, return_result=True
        )
        if dead:
            subs -= dead
            _remove_dead_subscribers(dead)
        if delivered:
            start_sent[state_key] = True
            _save_signal_state(account_id, state)
        else:
            logger.warning(
                f"[{tf}] TP reanalysis start notice not delivered — retrying."
            )
        return False

    if time.time() < deadline:
        return False

    text = (
        f"<pre>{label_prefix}✅ REANALYSIS COMPLETE\n"
        f"{'─' * 34}\n"
        "Fresh market analysis completed.\n"
        "Waiting for a valid setup...\n"
        f"{'─' * 34}</pre>"
    )
    dead, delivered = await _broadcast_text(
        bot, subs, text, return_result=True
    )
    if dead:
        subs -= dead
        _remove_dead_subscribers(dead)
    if not delivered:
        logger.warning(
            f"[{tf}] TP reanalysis completion notice not delivered — retrying."
        )
        return False

    # This stream is now deliberately re-armed. Clearing every old signal
    # marker prevents a completed trade's setup, direction, or warning state
    # from influencing the fresh analysis that follows in this scan.
    for mapping in (
        (state.active_signal if state else _active_signal),
        (state.closed_signal if state else _closed_signal),
        (state.tf_last_fired if state else _tf_last_fired),
        (state.pending_signal if state else _pending_signal),
        (state.momentum_shift_warned if state else _momentum_shift_warned),
        (state.forming_alert_sent if state else _forming_alert_sent),
        (state.forming_alert_last_sent if state else _forming_alert_last_sent),
        (state.forming_alert_message_ids if state else _forming_alert_message_ids),
        (state.sl_cooldown_until if state else _sl_cooldown_until),
        (state.tp_cooldown_until if state else _tp_cooldown_until),
        reanalysis_until,
        start_sent,
    ):
        mapping.pop(state_key, None)
    _save_signal_state(account_id, state)
    logger.info(f"[{tf}] Fresh post-TP analysis window complete.")
    return True


def _post_entry_tf_extremes(
    data,
    current_price: float,
    opened_at: float,
    timeframe: str = "",
    now: float | None = None,
    recover_missed: bool = False,
):
    """Return verified candle extremes for exit checks.

    Simulated OHLCV is suitable for keeping charts and analysis alive, but it
    must never close a real tracked trade.  A generated wick can otherwise
    fabricate an SL/TP touch while the spot feed shows the trade is still
    live.  During normal operation only the newest verified post-entry candle
    is used: older normalized futures candles can shift when the
    futures/spot basis changes. During the first scans after a restart,
    ``recover_missed`` replays all verified post-entry candles available in the
    fresh feed so an SL/TP hit during downtime is not silently lost.
    """
    if data is None or not getattr(data, "highs", None) or not getattr(data, "lows", None):
        return None
    if getattr(data, "is_simulated", False):
        return None
    if not is_verified_spot_candle_source(
        getattr(data, "candle_source", "unknown")
    ):
        logger.warning(
            "[%s] Ignoring candle extremes without a verified XAU/USD spot "
            "candle source.",
            timeframe,
        )
        return (current_price, current_price)

    now = time.time() if now is None else now
    period = _TF_PERIOD_SECONDS.get(timeframe)
    fetched_at = _safe_float(getattr(data, "fetched_at", 0.0))
    if period and fetched_at > 0:
        # A cached fetch is acceptable, but an object older than one candle
        # plus a small grace period is not reliable exit evidence.  Returning
        # spot-only evidence here prevents a stale historical wick from
        # closing a live trade.
        if now - fetched_at > period + 5 * 60:
            logger.warning(
                "[%s] Ignoring stale OHLCV for exit detection (age %.0fs).",
                timeframe,
                now - fetched_at,
            )
            return (current_price, current_price)

    highs = data.highs
    lows = data.lows
    timestamps = getattr(data, "timestamps", [])
    if timestamps and opened_at > 0:
        indices = []
        for i, ts in enumerate(timestamps):
            try:
                ts = float(ts)
            except (TypeError, ValueError):
                continue
            if (
                ts >= opened_at
                and ts <= now
                and i < len(highs)
                and i < len(lows)
                and (
                    recover_missed
                    or not period
                    or 0 <= now - ts <= period + 5 * 60
                )
            ):
                indices.append(i)
        if not indices:
            # No verified post-entry candle exists yet.  Use spot only.
            return (current_price, current_price)
        if not recover_missed:
            # Only the newest post-entry candle is valid live exit evidence.
            # Reusing older normalized futures candles can replay a stale wick
            # after the futures/spot basis changes.
            indices = indices[-1:]
        else:
            logger.info(
                "[%s] Recovering exit evidence from %d post-entry candles "
                "after restart.",
                timeframe or "?",
                len(indices),
            )
        return (
            max(highs[i] for i in indices),
            min(lows[i] for i in indices),
        )

    # Without timestamps we cannot prove that a candle formed after entry.
    return (current_price, current_price)


def _entry_price_is_currently_valid(
    analysis,
    current_price: float,
    *,
    price_source: str = "spot",
    symbol: str = "XAU/USD",
) -> bool:
    """Reject stale entry plans that are already beyond their trade levels.

    The analysis and the live quote are fetched independently.  During a fast
    move, an otherwise valid analysis can finish after spot has already crossed
    its stop or final target.  Broadcasting that plan creates a position that
    the next tracker pass closes immediately, which looks like an entry that
    never appeared in /active.
    """
    try:
        price = float(current_price)
        entry = float(analysis.entry)
        stop = float(analysis.stop_loss)
        tp1 = float(analysis.tp1)
        tp3 = float(getattr(analysis, "tp3", 0.0) or 0.0)
        atr = float(getattr(analysis, "atr", 0.0) or 0.0)
    except (AttributeError, TypeError, ValueError):
        return False

    if (
        price_source != "spot"
        or symbol != "XAU/USD"
        or getattr(analysis, "price_source", "spot") != "spot"
        or not is_verified_spot_candle_source(
            getattr(analysis, "candle_source", "unknown")
        )
        or price <= 0
        or entry <= 0
        or stop <= 0
        or tp1 <= 0
    ):
        return False
    report = getattr(analysis, "institutional_report", {}) or {}
    mode_rules = report.get("mode_rules", {}) or {}
    maximum_entry_distance_atr = _safe_float(
        mode_rules.get("maximum_live_entry_distance_atr"),
        0.35,
    )
    if maximum_entry_distance_atr <= 0:
        return False
    near_entry_distance = max(
        abs(entry) * 0.00015,
        atr * maximum_entry_distance_atr,
        0.05,
    )
    if abs(price - entry) > near_entry_distance:
        return False

    if analysis.action == "BUY":
        # A BUY is no longer a new actionable plan after its stop or first
        # target has been crossed.  TP3 is optional for legacy plans.
        return price > stop and price < tp1 and (not tp3 or price < tp3)
    if analysis.action == "SELL":
        return price < stop and price > tp1 and (not tp3 or price > tp3)
    return False


def get_signal_lock_info(
    tf: str, state: AccountAlertState | None = None
) -> str:
    """Return a human-readable lock status for a timeframe, or '' if no lock."""
    active_signal = state.active_signal if state else _active_signal
    tf_last_fired = state.tf_last_fired if state else _tf_last_fired
    direction = active_signal.get(tf)
    if not direction:
        return ""
    last_fired = tf_last_fired.get(tf, 0.0)
    elapsed    = int((time.time() - last_fired) // 60)
    return f"Alert sent {elapsed}m ago ({direction}) — waiting for signal to reset"


def _reconcile_signal_locks(
    active_signal: Dict[str, str],
    tf_last_fired: Dict[str, float],
    pending_signal: Dict[str, str],
    active_trades: list[dict],
    key_fn=None,
) -> None:
    """Remove entry locks that no longer have a persisted position owner.

    Signal state is a delivery guard, not a second position database. Older
    bot versions could save the lock after sending an entry but fail to save
    the trade, leaving /active empty while the timeframe stayed blocked.
    """
    owned_timeframes = {
        key_fn(trade) if key_fn else trade.get("timeframe")
        for trade in active_trades
        if trade.get("timeframe")
    }
    for timeframe in list(active_signal):
        if timeframe in owned_timeframes or timeframe in pending_signal:
            continue
        direction = active_signal.pop(timeframe, "")
        tf_last_fired.pop(timeframe, None)
        logger.warning(
            "[%s] Removed stale %s signal lock — no active persisted trade.",
            timeframe,
            direction or "unknown",
        )


def _reconcile_terminal_cooldowns(
    sl_cooldown_until: Dict[str, float],
    terminal_trades: list[dict],
    key_fn=None,
) -> None:
    """Restore persisted SL cooldowns before stale signal locks are cleaned.

    A restart can occur after the tracker has closed a trade but before the
    in-memory alert state has saved its cooldown.  The trade record remains the
    authoritative source for a still-active post-SL cooldown.
    """
    now = time.time()
    for trade in terminal_trades:
        if trade.get("status") not in {"sl_hit", "tp1_sl_hit"}:
            continue
        timeframe = key_fn(trade) if key_fn else trade.get("timeframe")
        cooldown_until = _safe_float(trade.get("cooldown_until"))
        if not timeframe or cooldown_until <= now:
            continue
        if cooldown_until > _safe_float(sl_cooldown_until.get(timeframe)):
            sl_cooldown_until[timeframe] = cooldown_until
            logger.info(
                "[%s] Restored post-SL cooldown from persisted trade "
                "(%.0fs remaining).",
                timeframe,
                cooldown_until - now,
            )


async def _send_setup_forming_alert(
    bot, subs: Set[int], a, tf: str, forming_dir: str,
    state: AccountAlertState | None = None,
    *, lock_key: str | None = None, stream_label: str = "",
    early_warning: bool = False, early_entry_watch: bool = False,
) -> None:
    """
    Send a provisional early-entry alert without claiming the timeframe.

    This is intentionally separate from the confirmed entry path.  It gives
    Scalp users an actionable heads-up while the stricter institutional gate
    continues to evaluate the selected timeframe.
    """
    forming_alert_sent = state.forming_alert_sent if state else _forming_alert_sent
    forming_alert_last_sent = (
        state.forming_alert_last_sent if state else _forming_alert_last_sent
    )
    forming_alert_message_ids = (
        state.forming_alert_message_ids if state else _forming_alert_message_ids
    )
    key = lock_key or tf
    if forming_alert_sent.get(key) == forming_dir:
        last_sent = float(forming_alert_last_sent.get(key, 0.0) or 0.0)
        if last_sent and time.time() - last_sent < FORMING_ALERT_RETRY_SECONDS:
            return

    arrow = "📈" if forming_dir == "BUY" else "📉"
    kz_tag = f"  🔔 {a.kill_zone}" if getattr(a, "is_kill_zone", False) else ""
    votes  = getattr(a, "buy_votes", 0) if forming_dir == "BUY" else getattr(a, "sell_votes", 0)
    price = getattr(a, "price", 0.0)
    adx = getattr(a, "adx", 0.0)
    confidence = getattr(a, "confidence", 0)
    institutional_score = getattr(a, "confidence_score", 0)
    early_entry = getattr(a, "early_entry", 0.0) or getattr(a, "limit_entry", 0.0)
    ote_high = getattr(a, "ote_high", 0.0)
    ote_low = getattr(a, "ote_low", 0.0)
    market_entry = _safe_float(getattr(a, "entry", 0.0), price) or price
    provisional_entry = _safe_float(early_entry, 0.0)
    if not provisional_entry or (
        forming_dir == "BUY" and provisional_entry > price
    ) or (
        forming_dir == "SELL" and provisional_entry < price
    ):
        provisional_entry = market_entry

    stop_loss = _safe_float(getattr(a, "stop_loss", 0.0), 0.0)
    tp1 = _safe_float(getattr(a, "tp1", 0.0), 0.0)
    tp2 = _safe_float(getattr(a, "tp2", 0.0), 0.0)
    tp3 = _safe_float(getattr(a, "tp3", 0.0), 0.0)
    valid_stop = (
        stop_loss > 0
        and ((forming_dir == "BUY" and stop_loss < provisional_entry)
             or (forming_dir == "SELL" and stop_loss > provisional_entry))
    )
    if not valid_stop:
        stop_loss = 0.0
    targets_are_ordered = (
        tp1 > market_entry and (not tp2 or tp2 > tp1) and (not tp3 or tp3 > (tp2 or tp1))
        if forming_dir == "BUY"
        else tp1 < market_entry and (not tp2 or tp2 < tp1) and (not tp3 or tp3 < (tp2 or tp1))
    )
    if not targets_are_ordered:
        tp1 = tp2 = tp3 = 0.0
    else:
        tp2_is_ordered = tp2 > tp1 if forming_dir == "BUY" else 0 < tp2 < tp1
        tp3_is_ordered = (
            tp3 > (tp2 or tp1)
            if forming_dir == "BUY"
            else 0 < tp3 < (tp2 or tp1)
        )
        if not tp2_is_ordered:
            tp2 = 0.0
            tp3 = 0.0
        elif not tp3_is_ordered:
            tp3 = 0.0

    def _provisional_level(value: float) -> str:
        return f"{value:,.2f}" if value else "Not established"

    if early_entry_watch:
        alert_title = "⚠️  PROVISIONAL EARLY ENTRY  (SETUP FORMING)"
        if early_entry and early_entry != price:
            watch_line = f"  Watch limit : {provisional_entry:,.2f}\n"
        elif ote_low and ote_high:
            watch_line = f"  Watch OTE   : {ote_low:,.2f} – {ote_high:,.2f}\n"
        else:
            watch_line = f"  Entry      : {provisional_entry:,.2f}\n"
        plan_lines = (
            f"  Entry      : {provisional_entry:,.2f}\n"
            f"  Stop Loss  : {_provisional_level(stop_loss)}\n"
            f"  TP1        : {_provisional_level(tp1)}\n"
            f"  TP2        : {_provisional_level(tp2)}\n"
            f"  TP3        : {_provisional_level(tp3)}\n"
            "  Risk       : HIGH — provisional, manual review only\n"
        )
        status_line = "  Signal Status : EARLY ENTRY — provisional review only\n"
        decision_lines = (
            "  This is a provisional entry plan.\n"
            "  It is not saved as an active trade.\n"
            "  It is not a guaranteed entry.\n"
        )
    else:
        alert_title = (
            "⚠️  EARLY BEARISH WARNING"
            if early_warning and forming_dir == "SELL"
            else "⚠️  EARLY BULLISH WARNING"
            if early_warning and forming_dir == "BUY"
            else "⚠️  SETUP FORMING"
        )
        watch_line = (
            f"  Watch limit : {early_entry:,.2f}\n"
            if early_entry and early_entry != price
            else f"  Watch OTE    : {ote_low:,.2f} – {ote_high:,.2f}\n"
            if ote_low and ote_high
            else ""
        )
        plan_lines = ""
        status_line = "  Signal Status : EARLY ENTRY — provisional review only\n"
        decision_lines = (
            "  This is an early warning only.\n"
            "  Wait for the price-action trigger before treating it as confirmed.\n"
        )
    report = getattr(a, "institutional_report", {}) or {}
    entry_zone_low = _safe_float(
        getattr(a, "entry_zone_low", 0.0) or report.get("entry_zone", {}).get("low", 0.0)
    )
    entry_zone_high = _safe_float(
        getattr(a, "entry_zone_high", 0.0) or report.get("entry_zone", {}).get("high", 0.0)
    )
    entry_zone = (
        f"{entry_zone_low:,.2f} – {entry_zone_high:,.2f}"
        if entry_zone_low and entry_zone_high
        else "Not formed"
    )
    ema20 = _safe_float(getattr(a, "ema20", 0.0))
    ema50 = _safe_float(getattr(a, "ema50", 0.0))
    rsi14 = _safe_float(getattr(a, "rsi_value", 0.0))
    atr14 = _safe_float(getattr(a, "atr", 0.0))
    invalidation = _safe_float(
        getattr(a, "invalidation", 0.0) or getattr(a, "stop_loss", 0.0)
    )
    signal_status = getattr(a, "signal_status", "EARLY ENTRY") or "EARLY ENTRY"
    compatibility_evidence = (
        f"   Legacy evidence: {votes}/8 core indicators agree\n"
        if not hasattr(a, "signal_status")
        else ""
    )
    text = (
        f"<pre>{alert_title}  —  {stream_label + '  ' if stream_label else ''}XAU/USD  {tf}\n"
        f"{'─' * 34}\n"
        f"{arrow}  Market Bias : {forming_dir}\n"
        f"   Current Market Condition: {getattr(a, 'market_condition', 'N/A')}\n"
        f"   20 EMA   : {ema20:,.2f}   50 EMA: {ema50:,.2f}\n"
        f"   RSI 14   : {rsi14:.1f}   ATR 14: {atr14:,.2f}{kz_tag}\n"
        f"   Entry Zone: {entry_zone}\n"
        f"   Early Entry: {provisional_entry:,.2f}\n"
        f"   Stop-Loss : {stop_loss:,.2f}\n"
        f"   Take-Profit: {tp1:,.2f}\n"
        f"   Risk-to-Reward: 1:{_safe_float(getattr(a, 'rr_ratio', 0.0), 0.0):.2f}\n"
        f"   Invalidation: {invalidation:,.2f}\n"
        f"   Price action: {getattr(a, 'price_action_setup', '') or 'Developing'}\n"
        f"   Signal Status: {signal_status}\n"
        f"{compatibility_evidence}"
        f"{status_line}"
        f"{watch_line}"
        f"{plan_lines}"
        f"{'─' * 34}\n"
        f"{decision_lines}"
        f"</pre>"
    )
    # Replace the previous warning for this timeframe/stream instead of
    # leaving stale bullish and bearish cards in the chat together.
    previous_messages = forming_alert_message_ids.pop(key, {})
    await _delete_messages(bot, previous_messages)
    dead, delivered, message_ids = await _broadcast_text(
        bot, subs, text, return_result=True, return_messages=True
    )
    if dead:
        subs -= dead
        _remove_dead_subscribers(dead)
    if delivered:
        forming_alert_sent[key] = forming_dir
        forming_alert_last_sent[key] = time.time()
        forming_alert_message_ids[key] = message_ids
        logger.info(f"[{tf}] Setup-forming pre-alert sent — {forming_dir} ({votes}/8 votes)")
    else:
        logger.warning(
            f"[{tf}] Setup-forming pre-alert not delivered — "
            "leaving notification state available for retry."
        )


async def _send_momentum_shift_warning(
    bot, subs: Set[int], trade: dict, tf: str, new_direction: str,
    *, confirmed: bool = False,
    state: AccountAlertState | None = None,
    lock_key: str | None = None, stream_label: str = "",
) -> None:
    """Notify once when a new direction conflicts with an active trade.

    ``confirmed`` distinguishes a full reversal signal from a three-vote
    setup-forming warning so the Telegram card does not understate the signal.
    """
    momentum_shift_warned = (
        state.momentum_shift_warned if state else _momentum_shift_warned
    )
    momentum_shift_message_ids = (
        state.momentum_shift_message_ids if state else _momentum_shift_message_ids
    )
    key = lock_key or tf
    if momentum_shift_warned.get(key) == new_direction:
        return

    old_direction = trade.get("direction", "UNKNOWN")
    entry = float(trade.get("entry", 0.0))
    sl = float(trade.get("sl", 0.0))
    bias_state = "confirmed" if confirmed else "forming"
    text = (
        f"<pre>⚠️  MOMENTUM SHIFT  —  {stream_label + '  ' if stream_label else ''}XAU/USD  {tf}\n"
        f"{'─' * 36}\n"
        f"  Open trade  : {old_direction} from {entry:,.2f}\n"
        f"  Stop loss   : {sl:,.2f}\n"
        f"  New bias    : {new_direction} {bias_state}\n"
        f"{'─' * 36}\n"
        f"  No new entry fired — the current\n"
        f"  {old_direction} trade still owns {tf}.\n"
        f"  Higher-timeframe filters may block\n"
        f"  the reversal until this trade closes.\n"
        f"{'─' * 36}</pre>"
    )
    # Keep only the latest momentum-shift card per account. Delete the old card
    # before sending so repeated direction changes cannot fill the chat.
    previous_messages = dict(momentum_shift_message_ids)
    momentum_shift_message_ids.clear()
    undeleted_messages = await _delete_messages(bot, previous_messages)
    if undeleted_messages:
        momentum_shift_message_ids.update(undeleted_messages)
        logger.warning(
            f"[{tf}] Momentum shift replacement skipped — "
            "the previous card could not be deleted."
        )
        return
    dead, delivered, message_ids = await _broadcast_text(
        bot, subs, text, return_result=True, return_messages=True
    )
    if dead:
        subs -= dead
        _remove_dead_subscribers(dead)
    if delivered:
        momentum_shift_warned[key] = new_direction
        momentum_shift_message_ids.update(message_ids)
        logger.info(
            f"[{tf}] Momentum shift warning sent — open {old_direction} "
            f"vs new {new_direction} bias."
        )
    else:
        logger.warning(
            f"[{tf}] Momentum shift warning not delivered — "
            "leaving notification state available for retry."
        )


async def _broadcast_text(
    bot, subs: Set[int], text: str, *, return_result: bool = False,
    return_messages: bool = False,
):
    """Send text to subscribers.

    The historical callers only need the set of dead chats. Alert delivery
    also needs to know whether at least one send succeeded so a transient
    Telegram error does not consume the signal lock.
    """
    dead: Set[int] = set()
    delivered = 0
    message_ids: Dict[str, int] = {}
    for chat_id in list(subs):
        try:
            message = await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML"
            )
            delivered += 1
            if return_messages and getattr(message, "message_id", None):
                message_ids[str(chat_id)] = int(message.message_id)
        except Exception as e:
            err = str(e).lower()
            if "blocked" in err or "not found" in err or "deactivated" in err:
                dead.add(chat_id)
            else:
                logger.warning(f"Text send failed for {chat_id}: {e}")
    if return_result and return_messages:
        return dead, delivered > 0, message_ids
    if return_result:
        return dead, delivered > 0
    return dead


async def _delete_messages(bot, message_ids: Dict[str, int]) -> Dict[str, int]:
    """Delete prior alert cards and return any that Telegram would not delete."""
    undeleted: Dict[str, int] = {}
    for chat_id, message_id in list(message_ids.items()):
        try:
            await bot.delete_message(
                chat_id=int(chat_id),
                message_id=int(message_id),
            )
        except Exception as e:
            error = str(e).lower()
            if "not found" not in error and "message to delete" not in error:
                undeleted[str(chat_id)] = int(message_id)
                logger.warning(
                    "Old alert card could not be deleted for %s/%s: %s",
                    chat_id,
                    message_id,
                    e,
                )
    return undeleted


async def _broadcast_photo(bot, subs: Set[int], img_bytes: bytes, caption: str) -> Set[int]:
    dead: Set[int] = set()
    for chat_id in list(subs):
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=InputFile(io.BytesIO(img_bytes), filename="xauusd_alert.jpg"),
                caption=caption,
            )
        except Exception as e:
            err = str(e).lower()
            if "blocked" in err or "not found" in err or "deactivated" in err:
                dead.add(chat_id)
            else:
                logger.warning(f"Photo send failed for {chat_id}: {e}")
    return dead


async def _send_result_image(
    bot, subs: Set[int], trade: dict, event: str, exit_price: float,
) -> bool:
    # Keep the low-level sender safe even if a future caller bypasses the
    # normal _send_verified_result_event wrapper.
    if not _is_verified_terminal_result(trade, event):
        logger.warning(
            f"[{trade.get('timeframe', '?')}] {event} result send skipped — "
            f"trade {trade.get('id') or '<missing>'} is not a verified terminal close."
        )
        return False

    direction  = trade["direction"]
    entry      = trade["entry"]
    sl         = trade["sl"]
    tp1        = trade["tp1"]
    tp2        = trade.get("tp2")
    confidence = trade.get("confidence", 80)
    timeframe  = trade.get("timeframe", "H1")
    rr_ratio   = trade.get("rr_ratio", 2.0)
    mode_name = str(trade.get("mode") or "")
    alert_label = _stream_alert_label(mode_name)
    alert_prefix = f"{alert_label} ALERT  |  " if alert_label else ""

    if event == "SL":
        result  = "LOSS"
        caption = (f"{alert_prefix}🔴 STOP LOSS HIT  |  XAU/USD  |  {timeframe}\n"
                   f"{direction}  Entry: {entry:,.2f}  Exit: {exit_price:,.2f}\n"
                   f"Price reached the stop {abs(entry - exit_price):,.2f} pts from entry")
    elif event == "TP3":
        result  = "WIN_TP2"
        tp3_val = trade.get("tp3", exit_price)
        caption = (f"{alert_prefix}🔄 ALL TP HIT — MAXIMUM TARGET  |  XAU/USD  |  {timeframe}\n"
                   f"{direction}  Entry: {entry:,.2f}  TP3: {tp3_val:,.2f}\n"
                   f"Price reached TP3: +{abs(entry - exit_price):,.2f} pts from entry")
    elif event == "TP1_FINAL":
        result = "WIN_TP1"
        caption = (
            f"{alert_prefix}✅ FINAL STRUCTURAL TARGET HIT  |  "
            f"XAU/USD  |  {timeframe}\n"
            f"{direction}  Entry: {entry:,.2f}  TP1: {tp1:,.2f}\n"
            f"Price reached TP1: +{abs(entry - exit_price):,.2f} pts from entry"
        )
    elif event == "TP2":
        result  = "WIN_TP2"
        tp3_val = trade.get("tp3")
        watching = f"  |  Watching for TP3 @ {tp3_val:,.2f}" if tp3_val else ""
        caption = (f"{alert_prefix}✅ TP2 HIT  |  XAU/USD  |  {timeframe}\n"
                   f"{direction}  Entry: {entry:,.2f}  TP2: {tp2:,.2f}\n"
                   f"Price reached TP2: +{abs(entry - exit_price):,.2f} pts from entry{watching}")
    elif event == "TP1_SL":
        result = "LOSS"
        if trade.get("close_reason") == "stop_loss":
            caption = (
                f"{alert_prefix}🔴 ORIGINAL STOP LOSS HIT AFTER TP1  |  "
                f"XAU/USD  |  {timeframe}\n"
                f"{direction}  Entry: {entry:,.2f}  Exit: {exit_price:,.2f}\n"
                f"TP1 {tp1:,.2f} was reached; the remaining position closed "
                f"at the original SL {sl:,.2f}"
            )
        else:
            caption = (
                f"{alert_prefix}🟠 BREAK-EVEN EXIT (after TP1)  |  "
                f"XAU/USD  |  {timeframe}\n"
                f"{direction}  Entry: {entry:,.2f}  Exit: {exit_price:,.2f}\n"
                f"TP1 {tp1:,.2f} was hit — protection moved to entry; "
                f"the original SL was {sl:,.2f}"
            )
    elif event == "TP1":
        result  = "WIN_TP1"
        tp3_val = trade.get("tp3")
        watching = f"  |  Watching for TP2 → TP3 @ {tp3_val:,.2f}" if tp3_val else "  |  Watching for TP2"
        caption = (f"{alert_prefix}✅ TP1 HIT  |  XAU/USD  |  {timeframe}\n"
                   f"{direction}  Entry: {entry:,.2f}  TP1: {tp1:,.2f}\n"
                   f"Price reached TP1: +{abs(entry - exit_price):,.2f} pts from entry{watching}")
    else:
        logger.warning(
            "[%s] Unsupported result event %r; no result card sent.",
            timeframe,
            event,
        )
        return False

    caption += (
        "\nMarket price-level event only; no broker order or fill is "
        "connected or confirmed. This is not realized P&L."
    )

    try:
        img_bytes = generate_result_image(
            direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            exit_price=exit_price, result=result,
            confidence=confidence, timeframe=timeframe, rr_ratio=rr_ratio,
        )
    except Exception as e:
        logger.error(f"Result image generation failed: {e}")
        img_bytes = None

    dead: Set[int] = set()
    delivered = 0
    for chat_id in list(subs):
        try:
            if img_bytes:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=io.BytesIO(img_bytes),
                    caption=caption,
                )
            else:
                await bot.send_message(chat_id=chat_id,
                                       text=f"<pre>{caption}</pre>", parse_mode="HTML")
            delivered += 1
        except Exception as e:
            err = str(e).lower()
            if "blocked" in err or "not found" in err or "deactivated" in err:
                dead.add(chat_id)
            else:
                logger.warning(f"Result send failed for {chat_id}: {e}")

    if dead:
        subs -= dead
        _remove_dead_subscribers(dead)
    logger.info(f"Result image sent: {result} @ {exit_price:.2f} to {len(subs)} sub(s)")
    return delivered > 0


_RESULT_EVENT_STATUS = {
    "SL": "sl_hit",
    "TP1_SL": "tp1_sl_hit",
    "TP1_FINAL": "tp1_final_hit",
    "TP3": "tp3_hit",
}
_PARTIAL_RESULT_EVENT_STATUS = {
    "TP1": "tp1_hit",
    "TP2": "tp2_hit",
}


def _is_verified_terminal_result(trade: dict, event: str) -> bool:
    """Require persisted closure evidence before sending a result card."""
    partial_status = _PARTIAL_RESULT_EVENT_STATUS.get(event)
    if partial_status:
        return (
            trade.get("status") == partial_status
            and bool(trade.get(f"{event.lower()}_hit"))
        )
    expected_status = _RESULT_EVENT_STATUS.get(event)
    if not expected_status:
        return False
    if (
        trade_tracker.is_active_trade(trade)
        or trade.get("status") != expected_status
    ):
        return False

    # A status by itself is not proof that this scan closed the trade.  The
    # tracker writes both fields atomically with terminal SL transitions, so
    # requiring them prevents stale/status-only records from generating an SL
    # notification.
    if event == "SL":
        return (
            _safe_float(trade.get("closed_at")) > 0
            and trade.get("close_reason") == "stop_loss"
        )
    if event == "TP1_SL":
        return (
            _safe_float(trade.get("closed_at")) > 0
            and trade.get("close_reason") in {"stop_loss", "break_even_stop"}
        )
    if event == "TP1_FINAL":
        return (
            _safe_float(trade.get("closed_at")) > 0
            and trade.get("close_reason") == "take_profit"
        )
    return True


def _has_other_active_trade_on_timeframe(
    trade: dict, account_id: int | None = None, *, same_mode_only: bool = False
) -> bool:
    """Prevent a delayed old result from confusing a newly active plan."""
    if account_id is None:
        # Legacy callers intentionally operate on the unscoped maintenance
        # view; production notification jobs always provide an account ID.
        return False
    trade_id = str(trade.get("id") or "")
    timeframe = trade.get("timeframe")
    if not timeframe:
        return False
    return any(
        str(active.get("id") or "") != trade_id
        and active.get("timeframe") == timeframe
        and (
            not same_mode_only
            or active.get("mode") == trade.get("mode")
        )
        for active in trade_tracker.get_active_trades(account_id)
    )


async def _send_verified_result_event(
    bot, subs: Set[int], trade: dict, event: str, exit_price: float,
    account_id: int | None = None,
) -> bool:
    """Send a result only for the current persisted, terminal trade record.

    ``check_trades`` is the sole source of exit events, but this second
    persisted-state check protects the notification layer from stale event
    objects, duplicate dispatch, and any future caller that passes an event
    for a still-active trade.
    """
    trade_id = str(trade.get("id") or "")
    persisted = (
        trade_tracker.get_trade_by_id(trade_id, account_id)
        if account_id is not None
        else trade_tracker.get_trade_by_id(trade_id)
    )
    if not persisted:
        logger.warning(f"Result notification skipped — trade {trade_id or '<missing>'} not found.")
        return False

    if not _is_verified_terminal_result(persisted, event):
        logger.warning(
            f"[{persisted.get('timeframe', '?')}] {event} notification skipped — "
            f"trade {trade_id} lacks verified terminal close evidence "
            f"(status={persisted.get('status')!r}, "
            f"reason={persisted.get('close_reason')!r})."
        )
        return False

    combined_account = (
        account_id is not None and get_user_mode(account_id) == COMBINED_MODE
    )
    if event in {"SL", "TP1_SL"} and _has_other_active_trade_on_timeframe(
        persisted, account_id, same_mode_only=combined_account
    ):
        logger.warning(
            "[%s] %s result suppressed — another active trade owns this "
            "timeframe for account %s.",
            persisted.get("timeframe", "?"),
            event,
            account_id,
        )
        return False

    if (
        persisted.get("result_notification_sent_at")
        or persisted.get("result_notification_pending") is False
    ):
        logger.info(
            f"[{persisted.get('timeframe', '?')}] Result notification already sent "
            f"for trade {trade_id}; skipping duplicate."
        )
        return False

    delivered = await _send_result_image(
        bot, subs, persisted, event, exit_price
    )
    if delivered:
        if account_id is None:
            trade_tracker.mark_result_notification_sent(trade_id)
        else:
            trade_tracker.mark_result_notification_sent(trade_id, account_id)
    return delivered


_LIFECYCLE_EVENTS = {"ENTRY", "INVALIDATED"}


async def _send_lifecycle_notification(
    bot,
    subs: Set[int],
    trade: dict,
    event: str,
    account_id: int | None = None,
) -> bool:
    """Send pending-entry lifecycle updates without treating them as TP results."""
    if event not in _LIFECYCLE_EVENTS:
        return False

    trade_id = str(trade.get("id") or "")
    async with _lifecycle_notification_lock:
        persisted = (
            trade_tracker.get_trade_by_id(trade_id, account_id)
            if account_id is not None
            else trade_tracker.get_trade_by_id(trade_id)
        )
        if (
            not persisted
            or not persisted.get("lifecycle_notification_pending")
            or persisted.get("lifecycle_notification_event") != event
        ):
            return False

        direction = str(persisted.get("direction") or "UNKNOWN")
        timeframe = str(persisted.get("timeframe") or "unknown")
        entry = _safe_float(persisted.get("entry"))

        if event == "ENTRY":
            touched_price = _safe_float(persisted.get("entry_touch_quote"))
            if touched_price <= 0:
                logger.warning(
                    "[%s] Entry lifecycle alert skipped — persisted touch price is missing.",
                    timeframe,
                )
                return False
            text = (
                f"<pre>ENTRY LEVEL TOUCHED | XAU/USD | {timeframe}\n"
                f"{direction} | Planned entry: {entry:,.2f}\n"
                f"Observed quote: {touched_price:,.2f}\n"
                "Broker fill: NOT CONFIRMED.\n"
                "This is a tracked price-level event, not an order.</pre>"
            )
        else:
            evidence = persisted.get("invalidation_evidence") or {}
            quote = _safe_float(evidence.get("quote"))
            level = _safe_float(evidence.get("invalidation_level"))
            if persisted.get("close_reason") == "entry_touch_failed_rr_validation":
                reason = "Entry touch failed the minimum risk/reward check."
                realized_rr = _safe_float(evidence.get("realized_rr"))
                minimum_rr = _safe_float(evidence.get("minimum_rr"))
                rr_line = (
                    f"Risk/reward: {realized_rr:.2f}R "
                    f"(minimum {minimum_rr:.2f}R)\n"
                    if minimum_rr > 0
                    else ""
                )
            else:
                reason = "Price crossed invalidation before entry confirmation."
                rr_line = ""
            evidence_lines = (
                f"Observed quote: {quote:,.2f}\n" if quote > 0 else ""
            ) + (
                f"Invalidation: {level:,.2f}\n" if level > 0 else ""
            )
            text = (
                f"<pre>PENDING ENTRY INVALIDATED | XAU/USD | {timeframe}\n"
                f"{direction} | Planned entry: {entry:,.2f}\n"
                f"{evidence_lines}{rr_line}{reason}\n"
                "No broker order or fill was created.</pre>"
            )

        dead, delivered = await _broadcast_text(
            bot, subs, text, return_result=True
        )
        if dead:
            subs -= dead
            _remove_dead_subscribers(dead)
        if delivered:
            if account_id is None:
                trade_tracker.mark_lifecycle_notification_sent(trade_id, event)
            else:
                trade_tracker.mark_lifecycle_notification_sent(
                    trade_id, event, account_id
                )
            logger.info(
                "[%s] %s lifecycle notification delivered.",
                timeframe,
                event,
            )
        else:
            logger.warning(
                "[%s] %s lifecycle notification not delivered; leaving it pending.",
                timeframe,
                event,
            )
        return delivered


def _suppress_expired_lifecycle_notifications(
    account_id: int | str | None = None,
) -> None:
    """Clear legacy expiry flags; expiry notices are intentionally silent."""
    for trade in trade_tracker.get_pending_lifecycle_notifications(account_id):
        if trade.get("lifecycle_notification_event") == "EXPIRED":
            trade_tracker.suppress_lifecycle_notification(
                str(trade.get("id") or ""),
                "EXPIRED",
                "Expired plans release their signal lock without a Telegram alert.",
                account_id,
            )


async def _retry_pending_lifecycle_notifications(
    bot,
    subs: Set[int],
    account_id: int | None = None,
    exclude_ids: set[str] | None = None,
) -> None:
    """Retry only explicitly supported lifecycle events, preserving failed sends."""
    _suppress_expired_lifecycle_notifications(account_id)
    excluded = exclude_ids or set()
    for trade in trade_tracker.get_pending_lifecycle_notifications(account_id):
        event = str(trade.get("lifecycle_notification_event") or "")
        trade_id = str(trade.get("id") or "")
        if not trade_id or trade_id in excluded:
            continue
        if event in _LIFECYCLE_EVENTS:
            await _send_lifecycle_notification(
                bot, subs, trade, event, account_id
            )
        else:
            logger.warning(
                "[%s] Unsupported pending lifecycle event %r remains unconsumed.",
                trade.get("timeframe", "?"),
                event,
            )


async def _send_sl_cooldown_notification(
    bot, subs: Set[int], trade: dict, event: str,
    account_id: int | None = None,
) -> bool:
    """Notify after a confirmed SL that this timeframe is on cooldown."""
    trade_id = str(trade.get("id") or "")
    persisted = (
        trade_tracker.get_trade_by_id(trade_id, account_id)
        if account_id is not None
        else trade_tracker.get_trade_by_id(trade_id)
    )
    if not persisted or not _is_verified_terminal_result(persisted, event):
        logger.warning(
            f"[{trade.get('timeframe', '?')}] cooldown notification skipped — "
            f"trade {trade_id or '<missing>'} is not a verified SL closure."
        )
        return False
    combined_account = (
        account_id is not None and get_user_mode(account_id) == COMBINED_MODE
    )
    if _has_other_active_trade_on_timeframe(
        persisted, account_id, same_mode_only=combined_account
    ):
        logger.warning(
            "[%s] cooldown notification suppressed — another active trade "
            "owns this timeframe for account %s.",
            persisted.get("timeframe", "?"),
            account_id,
        )
        return False
    if not persisted.get("cooldown_notification_pending"):
        return False

    timeframe = persisted.get("timeframe", "?")
    direction = persisted.get("direction", "?")
    entry = _safe_float(persisted.get("entry"))
    sl = _safe_float(persisted.get("sl"))
    duration = _safe_float(persisted.get("cooldown_duration_seconds"))
    cooldown_until = _safe_float(persisted.get("cooldown_until"))
    remaining_seconds = cooldown_until - time.time()
    duration_minutes = max(1, int(round(duration / 60))) if duration > 0 else 0
    remaining_minutes = (
        max(0, int((remaining_seconds + 59) // 60))
        if cooldown_until > 0
        else 0
    )
    remaining_text = (
        "cooldown has ended"
        if remaining_minutes == 0
        else f"about {remaining_minutes} min remaining"
    )

    if event == "TP1_SL" and persisted.get("close_reason") == "stop_loss":
        title = "ORIGINAL STOP LOSS HIT AFTER TP1"
        reason = (
            "TP1 had been reached; price later touched the original stop "
            "for the remaining position."
        )
    elif event == "TP1_SL":
        # Retain accurate messaging for break-even exits persisted by older
        # versions; new trades no longer close at entry after TP1.
        title = "BREAK-EVEN SL TRIGGERED"
        reason = "TP1 had already been reached; protection closed the trade at entry."
    else:
        title = "STOP LOSS TRIGGERED"
        reason = "The trade is confirmed closed by its stop-loss."
    stream_label = _stream_alert_label(persisted.get("mode"))
    label_prefix = f"{stream_label} ALERT  |  " if stream_label else ""
    text = (
        f"<pre>{label_prefix}🛑  {title}  —  XAU/USD  {timeframe}\n"
        f"{'─' * 38}\n"
        f"  Trade       : {direction}\n"
        f"  Entry       : {entry:,.2f}\n"
        f"  Stop loss   : {sl:,.2f}\n"
        f"  {reason}\n"
        f"{'─' * 38}\n"
        f"  Cooldown    : ACTIVE for {duration_minutes} min "
        f"({ _SL_COOLDOWN_CANDLES} {timeframe} candles)\n"
        f"  Remaining   : {remaining_text}\n"
        f"  No new {timeframe} entries will open during cooldown.\n"
        f"</pre>"
    )
    dead, delivered = await _broadcast_text(
        bot, subs, text, return_result=True
    )
    if dead:
        subs -= dead
        _remove_dead_subscribers(dead)
    if delivered:
        if account_id is None:
            trade_tracker.mark_cooldown_notification_sent(trade_id)
        else:
            trade_tracker.mark_cooldown_notification_sent(trade_id, account_id)
        logger.info(
            f"[{timeframe}] SL cooldown notification sent — "
            f"{remaining_text}."
        )
    else:
        logger.warning(
            f"[{timeframe}] SL cooldown notification not delivered — "
            "leaving notification state available for retry."
        )
    return delivered


def _pending_result_event(trade: dict) -> Optional[str]:
    """Map a persisted terminal result to its notification event."""
    status = trade.get("status")
    return next(
        (event for event, expected in _RESULT_EVENT_STATUS.items() if expected == status),
        None,
    )


async def _broadcast_mode_scoped_market_cards(
    bot,
    subscribers: Set[int],
    card_builder,
    label: str,
) -> tuple[Set[int], int]:
    """Analyze and broadcast cards only with each account's selected stream(s)."""
    grouped_recipients: dict[tuple[tuple[str, str], ...], Set[int]] = {}
    for account_id in sorted(subscribers):
        try:
            streams = get_monitoring_streams(account_id)
            specs = tuple(
                (analysis_mode, timeframe)
                for _, timeframe, analysis_mode in streams
            )
            if not specs:
                logger.warning("%s skipped account %s: no selected analysis stream.", label, account_id)
                continue
            grouped_recipients.setdefault(specs, set()).add(account_id)
        except Exception as e:
            logger.error("%s could not resolve mode for account %s: %s", label, account_id, e)

    dead: Set[int] = set()
    delivered = 0
    for specs, recipients in grouped_recipients.items():
        analyses = await asyncio.gather(
            *(_safe_analyze(timeframe, mode=mode) for mode, timeframe in specs)
        )
        if any(analysis is None for analysis in analyses):
            logger.warning(
                "%s skipped %s account(s): selected-mode analysis failed for %s.",
                label,
                len(recipients),
                specs,
            )
            continue
        text = "\n\n".join(card_builder(analysis) for analysis in analyses)
        account_dead, account_delivered = await _broadcast_text(
            bot, recipients, text, return_result=True
        )
        dead.update(account_dead)
        delivered += int(account_delivered)
    return dead, delivered


async def send_market_conditions_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Broadcast a market conditions update every 4 hours to all subscribers."""
    from src.market_hours import market_status
    from src.utils.formatting import market_conditions_card

    ms  = market_status()
    bot = context.application.bot
    subs = _load()

    if not subs:
        logger.info("Market conditions summary: no subscribers.")
        return

    if not ms["is_open"]:
        logger.info("Market conditions summary skipped — market closed.")
        return

    # Skip if a market-open notification was sent very recently (avoids double-up)
    if (time.time() - _open_notif_sent_at) < NOTIF_COOLDOWN:
        logger.info("Market conditions summary skipped — market-open notification sent recently.")
        return

    try:
        dead, delivered = await _broadcast_mode_scoped_market_cards(
            bot, subs, market_conditions_card, "Market conditions summary"
        )
        if dead:
            subs -= dead
            _save(subs)
        logger.info(
            "Market conditions summary sent to %s subscriber(s).", delivered
        )
    except Exception as e:
        logger.error(f"Market conditions summary failed: {e}")


async def _send_market_open_notification(bot, subs: Set[int]) -> None:
    from src.utils.formatting import market_open_card
    logger.info("Sending market-open notification...")
    try:
        dead, delivered = await _broadcast_mode_scoped_market_cards(
            bot, subs, market_open_card, "Market-open notification"
        )
        if dead:
            subs -= dead
            _save(subs)
        logger.info("Market-open sent to %s subscriber(s).", delivered)
    except Exception as e:
        logger.error(f"Market-open notification failed: {e}")


async def _send_market_close_notification(bot, subs: Set[int]) -> None:
    from src.utils.formatting import weekly_closed_recap_text
    logger.info("Sending market-close notification...")
    try:
        text = weekly_closed_recap_text()
        dead = await _broadcast_text(bot, subs, text)
        if dead:
            subs -= dead
            _save(subs)
        logger.info(f"Market-close sent to {len(subs)} subscriber(s).")
    except Exception as e:
        logger.error(f"Market-close notification failed: {e}")


async def _fire_signal(
    bot, subs: Set[int], a, tf: str, alert_label: str = ""
) -> bool:
    """Broadcast a single-TF entry signal: entry card + live chart."""
    # 1. Send the entry card (same format as /recommend Part 2)
    text = early_entry_card(a, alert_label=alert_label)
    dead, delivered = await _broadcast_text(
        bot, subs, text, return_result=True
    )
    if dead:
        subs -= dead
        _save(subs)

    # 2. Generate and broadcast the chart with trade levels drawn on it
    try:
        from src.chart_generator import generate_chart_image
        # The tracked trade uses the market entry.  A pullback/limit level is
        # useful context, but labeling it as the chart's sole "Entry" made
        # /active appear inconsistent with the alert.
        market_entry = a.entry
        limit_entry = getattr(a, "limit_entry", 0.0)
        img_bytes = await generate_chart_image(
            timeframe=tf,
            entry=market_entry,
            sl=a.stop_loss,
            tp1=a.tp1,
            tp2=a.tp2,
            tp3=a.tp3,
            direction=a.action,
        )
        if img_bytes:
            sl_dist = abs(market_entry - a.stop_loss)
            rr1 = abs(a.tp1 - market_entry) / sl_dist if sl_dist > 0 and a.tp1 else 0.0
            tp3_val = getattr(a, "tp3", None)
            rr3 = abs(tp3_val - market_entry) / sl_dist if sl_dist > 0 and tp3_val else 0.0
            tp3_str = f"   TP3: {tp3_val:,.2f} (1:{rr3:.2f})" if tp3_val else ""
            limit_str = (
                f"Limit: {limit_entry:,.2f}   "
                if limit_entry and limit_entry != market_entry
                else ""
            )
            entry_heading = {
                "SCALP": "⚡ SCALP ENTRY",
                "INTRA-HOUR": "📊 INTRA-HOUR ENTRY",
            }.get(alert_label, f"{alert_label} ALERT" if alert_label else "")
            caption = (
                f"{entry_heading + '  |  ' if entry_heading else ''}"
                f"XAU/USD {tf}  |  {a.action}  |  Grade {a.setup_quality}\n"
                f"{limit_str}Market: {market_entry:,.2f}   SL: {a.stop_loss:,.2f}\n"
                f"TP1: {a.tp1:,.2f} (1:{rr1:.2f}){tp3_str}"
            )
            dead2 = await _broadcast_photo(bot, subs, img_bytes, caption)
            if dead2:
                subs -= dead2
                _save(subs)
    except Exception as e:
        logger.warning(f"Alert chart failed ({tf}): {e}")

    logger.info(
        f"[{tf}] Alert fired: {a.action} @ {a.entry:.2f} "
        f"grade={a.setup_quality} win={a.win_probability}% "
        f"to {len(subs)} sub(s), text_delivered={delivered}"
    )
    return delivered


async def _fire_confluence(
    bot, subs: Set[int], signal_list: list, direction: str
) -> bool:
    """
    Broadcast ONE grouped alert when 3+ timeframes align on the same direction.
    signal_list: list of (tf, MarketAnalysis) tuples — all same direction.
    """
    from src.utils.formatting import confluence_alert_card

    # Reference TF priority is mode-independent: use the highest available
    # timeframe because it carries the broadest structure.
    from src.utils.formatting import timeframe_rank
    tf_priority = sorted(
        {tf for tf, _ in signal_list},
        key=timeframe_rank,
        reverse=True,
    )
    tfs_present = {tf for tf, _ in signal_list}
    ref_tf = next((tf for tf in tf_priority if tf in tfs_present), signal_list[0][0])
    ref_a  = next(a for tf, a in signal_list if tf == ref_tf)

    text = confluence_alert_card(signal_list, direction, ref_tf)
    dead, delivered = await _broadcast_text(
        bot, subs, text, return_result=True
    )
    if dead:
        subs -= dead
        _save(subs)

    # One chart using the reference TF
    try:
        from src.chart_generator import generate_chart_image
        img_bytes = await generate_chart_image(
            timeframe=ref_tf,
            entry=ref_a.entry,
            sl=ref_a.stop_loss,
            tp1=ref_a.tp1,
            tp2=ref_a.tp2,
            tp3=getattr(ref_a, "tp3", None),
            direction=direction,
        )
        if img_bytes:
            sl_dist = abs(ref_a.entry - ref_a.stop_loss)
            rr1 = abs(ref_a.tp1 - ref_a.entry) / sl_dist if sl_dist else 0.0
            tfs_str = " + ".join(tf for tf, _ in signal_list)
            caption = (
                f"CONFLUENCE {direction}  |  XAU/USD  |  {len(signal_list)} TFs\n"
                f"{tfs_str}\n"
                f"Ref {ref_tf}  Entry: {ref_a.entry:,.2f}   SL: {ref_a.stop_loss:,.2f}   TP1: {ref_a.tp1:,.2f} (1:{rr1:.2f})"
            )
            dead2 = await _broadcast_photo(bot, subs, img_bytes, caption)
            if dead2:
                subs -= dead2
                _save(subs)
    except Exception as e:
        logger.warning(f"Confluence chart failed: {e}")

    logger.info(
        f"Confluence {direction} alert fired — TFs: {[tf for tf, _ in signal_list]} "
        f"ref={ref_tf}  to {len(subs)} sub(s), text_delivered={delivered}"
    )
    return delivered


_STARTUP_STAMP = os.path.join(os.path.dirname(__file__), "..", "data", "startup_last.txt")
_STARTUP_COOLDOWN = 2 * 60 * 60  # 2 hours — suppresses spam on frequent restarts


def _startup_cooldown_ok() -> bool:
    """Return True only if at least 2 hours have passed since the last send."""
    try:
        with open(_STARTUP_STAMP) as f:
            last = float(f.read().strip())
        if time.time() - last < _STARTUP_COOLDOWN:
            return False
    except (FileNotFoundError, ValueError):
        pass
    return True


def _mark_startup_sent() -> None:
    try:
        with open(_STARTUP_STAMP, "w") as f:
            f.write(str(time.time()))
    except Exception as e:
        logger.warning(f"Could not write startup stamp: {e}")


async def send_startup_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Broadcast a reconnect card to all subscribers when the bot starts up.
    Suppressed if sent within the last 2 hours to prevent restart spam."""
    from src.utils.formatting import restart_summary_card

    if not _startup_cooldown_ok():
        logger.info("Startup summary suppressed — sent less than 2 hours ago.")
        return

    bot  = context.application.bot
    subs = _load()

    if not subs:
        logger.info("Startup summary: no subscribers.")
        return

    try:
        delivered = 0
        dead: Set[int] = set()
        for account_id in sorted(subs):
            account_trades = trade_tracker.get_all_trades(account_id)
            open_trades = trade_tracker.get_active_trades(account_id)
            recent = [
                t for t in account_trades
                if not trade_tracker.is_active_trade(t)
            ][:5]
            stats = trade_tracker.get_stats(account_id)
            text = restart_summary_card(open_trades, recent, stats)
            account_dead, account_delivered = await _broadcast_text(
                bot, {account_id}, text, return_result=True
            )
            dead.update(account_dead)
            delivered += int(account_delivered)
        if dead:
            subs -= dead
            _save(subs)
        if delivered:
            _mark_startup_sent()
        logger.info("Startup summary sent to %s subscriber(s).", delivered)
    except Exception as e:
        logger.error(f"Startup summary failed: {e}")


async def _check_and_alert_once(
    context: ContextTypes.DEFAULT_TYPE,
    account_id: int | None = None,
    state: AccountAlertState | None = None,
    respect_scan_cadence: bool = False,
) -> None:
    """Run one isolated scan for one Telegram account.

    The optional no-account path exists only for legacy unit-test callers.
    The scheduled production wrapper always supplies an account ID and a
    separately persisted AccountAlertState.
    """
    global _prev_market_open, _open_notif_sent_at, _close_notif_sent_at
    account_scan = account_id is not None
    if account_scan:
        state = state or _load_account_state(account_id)
        _sync_mode_state(account_id, state)
        mode_name = get_user_mode(account_id)
        mode_cfg = get_user_mode_config(account_id)
        scan_specs = _alert_stream_specs(account_id)
        scan_timeframes = list(dict.fromkeys(spec[1] for spec in scan_specs))
        subs = {account_id}
        active_signal = state.active_signal
        tf_last_fired = state.tf_last_fired
        pending_signal = state.pending_signal
        sl_cooldown_until = state.sl_cooldown_until
        tp_cooldown_until = state.tp_cooldown_until
        momentum_shift_warned = state.momentum_shift_warned
        forming_alert_sent = state.forming_alert_sent
        _clear_orphaned_pending_claims(
            pending_signal,
            account_id=account_id,
            state=state,
        )
    else:
        _sync_mode_state()
        mode_name = getattr(get_mode_config(), "name", "intraday")
        mode_cfg = get_mode_config()
        scan_timeframes = get_scan_timeframes()
        scan_specs = _alert_stream_specs()
        subs = _load()
        active_signal = _active_signal
        tf_last_fired = _tf_last_fired
        pending_signal = _pending_signal
        sl_cooldown_until = _sl_cooldown_until
        tp_cooldown_until = _tp_cooldown_until
        momentum_shift_warned = _momentum_shift_warned
        forming_alert_sent = _forming_alert_sent

    def _get_active_trades():
        return (
            trade_tracker.get_active_trades(account_id)
            if account_scan
            else trade_tracker.get_active_trades()
        )

    from src.market_hours import market_status
    ms       = market_status()
    now_open = ms["is_open"]
    bot      = context.application.bot
    now_ts   = time.time()

    # Resolve legacy expiry flags even when the market is closed. Expiry is
    # intentionally silent, so it must not stay in a retry queue forever.
    _suppress_expired_lifecycle_notifications(account_id)

    # Market transitions are broadcast once by check_and_alert() so every
    # subscribed account receives the same market-wide notice. The no-account
    # helper is retained for legacy maintenance/test callers and must not emit
    # a second transition notice beside the alert being tested.
    if not account_scan:
        _prev_market_open = now_open

    if not now_open:
        logger.info(f"Alert scan skipped — {ms['status_text']}")
        return

    if not subs:
        logger.info("Alert scan: no subscribers.")
        return

    # Lifecycle notices are price-independent once the tracker has persisted
    # the transition. Retry them before starting another analysis cycle.
    await _retry_pending_lifecycle_notifications(bot, subs, account_id)

    all_account_trades = (
        trade_tracker.get_all_trades(account_id)
        if account_scan
        else trade_tracker.get_all_trades()
    )

    # Migrate the original persisted TP3 cooldown into the explicit
    # reanalysis lifecycle when recovering state written by an older build.
    reanalysis_until = state.tp_reanalysis_until if state else _tp_reanalysis_until
    reanalysis_start_sent = (
        state.tp_reanalysis_start_sent
        if state
        else _tp_reanalysis_start_sent
    )
    for state_key, deadline in list(
        (state.tp_cooldown_until if state else _tp_cooldown_until).items()
    ):
        if (
            _safe_float(deadline) > time.time()
            and state_key not in reanalysis_until
        ):
            reanalysis_until[state_key] = float(deadline)
            reanalysis_start_sent[state_key] = False

    # A terminal trade also carries its reanalysis deadline. This recovers the
    # gate if a process stopped after the trade was persisted but before the
    # account alert-state write completed.
    trade_key_fn = (
        (lambda trade: _trade_state_key(trade, combined=True))
        if account_scan and mode_name == COMBINED_MODE
        else (lambda trade: str(trade.get("timeframe") or ""))
    )
    for trade in all_account_trades:
        deadline = _safe_float(trade.get("tp_reanalysis_until"))
        state_key = trade_key_fn(trade)
        if (
            trade.get("status") == "tp3_hit"
            and state_key
            and deadline > time.time()
            and state_key not in reanalysis_until
        ):
            reanalysis_until[state_key] = deadline
            reanalysis_start_sent[state_key] = False

    reanalysis_blocked: set[str] = set()
    for stream_label, tf, _analysis_mode, state_key in scan_specs:
        if not await _advance_tp_reanalysis(
            bot,
            subs,
            state_key,
            tf,
            stream_label,
            state=state,
            account_id=account_id,
        ):
            reanalysis_blocked.add(state_key)

    # Make the persisted trade store authoritative over any stale signal lock
    # left by an older alert-before-persistence cycle. Restore cooldowns first:
    # a recently stopped trade must not become eligible merely because a
    # restart removed its now-ownerless signal lock.
    _reconcile_terminal_cooldowns(
        sl_cooldown_until,
        all_account_trades,
        key_fn=(
            (lambda trade: _trade_state_key(trade, combined=True))
            if account_scan and mode_name == COMBINED_MODE
            else None
        ),
    )
    _reconcile_signal_locks(
        active_signal,
        tf_last_fired,
        pending_signal,
        _get_active_trades(),
        key_fn=(
            (lambda trade: _trade_state_key(trade, combined=True))
            if account_scan and mode_name == COMBINED_MODE
            else None
        ),
    )

    # ── Check open trades for TP/SL hits ──────────────────────────────────────
    # Use each open trade's own timeframe candle (high/low) rather than a
    # single spot-price snapshot — a 30s poll can miss a brief wick through
    # TP/SL and either report the wrong exit price or miss the touch outright.
    #
    # We use the newest verified post-entry candle only. Older normalized
    # futures candles can retain a wick from before the current spot/futures
    # basis settled and must not be replayed as a fresh exit.
    #
    # tfs_closed_this_cycle: tracks TFs whose trade closed in this scan so the
    # signal-scanner below skips them — prevents same-cycle re-entry before
    # the terminal-exit cooldown has been saved and the analysis re-fetched.
    tfs_closed_this_cycle: set = set()
    current_price = 0.0
    exit_quote = {"symbol": "UNKNOWN", "source": "unavailable"}
    try:
        current_price = await get_gold_price()
        if current_price > 0:
            exit_quote = get_cached_gold_quote(current_price)
            # Include tp2_hit trades that are still watching for TP3
            active_trades = [
                t for t in _get_active_trades()
                if t.get("timeframe")
            ]
            open_tfs = {t.get("timeframe") for t in active_trades}

            # For each trade scope, record the earliest trade open time. In
            # combined mode the scope includes the engine, so two trades on
            # the same candle timeframe do not share pre-entry evidence.
            combined_trade_scope = account_scan and mode_name == COMBINED_MODE
            trade_opened_at: Dict[object, float] = {}
            for t in active_trades:
                tf = t.get("timeframe")
                oa = t.get("opened_at", 0.0)
                scope = (
                    (t.get("mode"), tf)
                    if combined_trade_scope
                    else tf
                )
                if tf and (
                    scope not in trade_opened_at
                    or oa < trade_opened_at[scope]
                ):
                    trade_opened_at[scope] = oa

            tf_extremes: Dict[str, tuple] = {}
            if open_tfs:
                ohlcv_results = await asyncio.gather(
                    *[fetch_ohlcv(tf) for tf in open_tfs],
                    return_exceptions=True,
                )
                for tf, data in zip(open_tfs, ohlcv_results):
                    if isinstance(data, Exception):
                        logger.warning(f"[{tf}] Skipping candle extremes — OHLCV fetch failed.")
                        continue
                    if data is None or not data.highs:
                        continue
                    if getattr(data, "is_simulated", False):
                        logger.warning(
                            f"[{tf}] Skipping simulated OHLCV for TP/SL detection."
                        )
                        # Do not even derive spot-only extremes from a
                        # simulated candle.  The tracker may use spot-only
                        # evidence safely, but keeping this branch explicit
                        # prevents a future change from accidentally passing
                        # generated candle wicks into exit detection.
                        continue

                    scopes = (
                        [
                            scope for scope in trade_opened_at
                            if isinstance(scope, tuple) and scope[1] == tf
                        ]
                        if combined_trade_scope
                        else [tf]
                    )
                    if not scopes:
                        continue
                    for scope in scopes:
                        opened_at = trade_opened_at.get(scope, 0.0)
                        recover_missed = (
                            opened_at < _PROCESS_STARTED_AT
                            and now_ts - _PROCESS_STARTED_AT
                            <= _STARTUP_EXIT_RECOVERY_SECONDS
                        )
                        extremes = _post_entry_tf_extremes(
                            data,
                            current_price,
                            opened_at,
                            timeframe=tf,
                            now=now_ts,
                            recover_missed=recover_missed,
                        )
                        if extremes is not None:
                            tf_extremes[scope] = extremes

            async with _trade_exit_lock:
                events = trade_tracker.check_trades(
                    current_price,
                    tf_extremes=tf_extremes,
                    account_id=account_id,
                    bid=exit_quote.get("bid"),
                    ask=exit_quote.get("ask"),
                    symbol=exit_quote.get("symbol", "XAU/USD"),
                    price_source=exit_quote.get("source", "unavailable"),
                )
            event_trade_ids: set[str] = set()
            cooldown_event_trade_ids: set[str] = set()
            for ev in events:
                event_trade_id = str(ev["trade"].get("id") or "")
                if event_trade_id:
                    event_trade_ids.add(event_trade_id)
                closed_tf = ev["trade"].get("timeframe")
                if ev["event"] == "EXPIRED":
                    # Silently release the lock — no message sent for expired trades.
                    # Without this, the timeframe stays locked after expiry and the
                    # next genuine entry signal is permanently suppressed.
                    trade_tracker.suppress_lifecycle_notification(
                        event_trade_id,
                        "EXPIRED",
                        "Expired plans release their signal lock without a Telegram alert.",
                        account_id,
                    )
                    logger.info(f"[{closed_tf}] Trade expired — signal lock released.")
                    if closed_tf:
                        closed_key = _trade_state_key(
                            ev["trade"],
                            combined=account_scan and mode_name == COMBINED_MODE,
                        )
                        clear_signal_lock(
                            closed_key, state=state, account_id=account_id
                        )
                        tfs_closed_this_cycle.add(closed_key)
                    continue
                if ev["event"] in _LIFECYCLE_EVENTS:
                    await _send_lifecycle_notification(
                        bot, subs, ev["trade"], ev["event"], account_id
                    )
                else:
                    await _send_verified_result_event(
                        bot,
                        subs,
                        ev["trade"],
                        ev["event"],
                        ev["exit_price"],
                        account_id,
                    )
                # TP1 is a partial milestone, not a closed trade. Keep the
                # timeframe locked while TP2/TP3 is still being tracked.
                # Only terminal events release the entry lock.
                if closed_tf and not trade_tracker.is_active_trade(ev["trade"]):
                    is_loss = ev["event"] in ("SL", "TP1_SL")
                    is_final_target = ev["event"] in ("TP3", "TP1_FINAL")
                    closed_key = _trade_state_key(
                        ev["trade"],
                        combined=account_scan and mode_name == COMBINED_MODE,
                    )
                    cooldown_until = clear_signal_lock(
                        closed_key,
                        after_sl=is_loss,
                        after_tp=is_final_target,
                        state=state,
                        account_id=account_id,
                    )
                    tfs_closed_this_cycle.add(closed_key)
                    if is_final_target:
                        stream_label = next(
                            (
                                label
                                for label, _tf, _mode, state_key in scan_specs
                                if state_key == closed_key
                            ),
                            _stream_alert_label(ev["trade"].get("mode")),
                        )
                        await _advance_tp_reanalysis(
                            bot,
                            subs,
                            closed_key,
                            closed_tf,
                            stream_label,
                            state=state,
                            account_id=account_id,
                        )
                    if is_loss and cooldown_until and event_trade_id:
                        cooldown_event_trade_ids.add(event_trade_id)
                        period = _TF_PERIOD_SECONDS.get(
                            closed_tf, _DEFAULT_TF_PERIOD_SECONDS
                        )
                        if trade_tracker.mark_cooldown_notification_pending(
                            event_trade_id,
                            cooldown_until,
                            _SL_COOLDOWN_CANDLES * period,
                            account_id,
                        ):
                            # This follows the verified terminal transition and
                            # the cooldown being applied, never an active trade.
                            await _send_sl_cooldown_notification(
                                bot, subs, ev["trade"], ev["event"], account_id
                            )
                elif closed_tf:
                    logger.info(
                        f"[{closed_tf}] {ev['event']} recorded — trade remains active; "
                        "entry lock retained."
                    )

            # A terminal trade remains pending when Telegram delivery failed.
            # Retry it on a later scan, but never re-send an event already
            # handled during this cycle.
            for pending_trade in trade_tracker.get_pending_result_notifications(account_id):
                pending_id = str(pending_trade.get("id") or "")
                if not pending_id or pending_id in event_trade_ids:
                    continue
                pending_event = _pending_result_event(pending_trade)
                if pending_event:
                    await _send_verified_result_event(
                        bot,
                        subs,
                        pending_trade,
                        pending_event,
                        float(
                            pending_trade.get("sl")
                            or pending_trade.get("entry")
                            or 0.0
                        ),
                        account_id,
                    )

            # A confirmed SL cooldown notice remains pending when Telegram
            # delivery fails. Retry it without re-running exit detection.
            for pending_trade in trade_tracker.get_pending_cooldown_notifications(account_id):
                pending_id = str(pending_trade.get("id") or "")
                if not pending_id or pending_id in cooldown_event_trade_ids:
                    continue
                pending_event = (
                    "TP1_SL"
                    if pending_trade.get("status") == "tp1_sl_hit"
                    else "SL"
                )
                await _send_sl_cooldown_notification(
                    bot, subs, pending_trade, pending_event, account_id
                )
    except Exception as e:
        logger.error(f"Trade check failed: {e}")

    # ── Scan timeframes for entry signals ─────────────────────────────────────
    # Each timeframe alerts independently. One card per timeframe per direction
    # change — lock releases only when the signal flips or the trade closes.
    analysis_scan_specs = (
        _due_analysis_streams(scan_specs, account_id)
        if respect_scan_cadence
        else scan_specs
    )
    analyses = await asyncio.gather(
        *[
            _safe_analyze(tf, engine_mode)
            for _, tf, engine_mode, _ in analysis_scan_specs
        ],
        return_exceptions=True,
    )

    # Pass 1 — log all results, collect newly-triggered signals
    new_signals: list = []   # (stream, key, tf, engine mode, analysis) entries
    for (stream_label, tf, analysis_mode, state_key), a in zip(
        analysis_scan_specs, analyses
    ):
        scan_cfg = (
            mode_cfg
            if not (account_scan and mode_name == COMBINED_MODE)
            else MODES[analysis_mode]
        )
        if a is None or isinstance(a, Exception):
            if isinstance(a, Exception):
                logger.error(f"[{tf}] Analysis raised: {a}")
            continue

        # Skip TFs whose trade just closed this cycle — the post-SL cooldown
        # is set, but a fresh analysis could pass _should_send before the lock
        # is fully persisted.  Skipping here guarantees no same-cycle re-entry.
        if state_key in tfs_closed_this_cycle:
            logger.info(f"[{tf}] Skipping signal scan — trade closed this cycle, cooldown pending.")
            continue

        logger.info(
            f"[{tf}] scan: status={getattr(a, 'signal_status', 'UNKNOWN')} "
            f"action={a.action} condition={getattr(a, 'market_condition', 'UNKNOWN')} "
            f"ema20={getattr(a, 'ema20', 0.0):.2f} "
            f"ema50={getattr(a, 'ema50', 0.0):.2f} "
            f"rsi14={getattr(a, 'rsi_value', 0.0):.1f} "
            f"atr14={getattr(a, 'atr', 0.0):.2f} "
            f"setup={getattr(a, 'price_action_setup', '') or 'none'}"
        )

        price_source = getattr(a, "price_source", "unknown")
        candle_source = getattr(a, "candle_source", "unknown")
        if (
            price_source != "spot"
            or not is_verified_spot_candle_source(candle_source)
        ):
            logger.warning(
                "[%s] Signal suppressed — XAU/USD spot quote and verified "
                "spot candles are required (price=%s candles=%s).",
                tf,
                price_source,
                candle_source,
            )
            continue

        if state_key in reanalysis_blocked:
            logger.info(
                f"[{tf}] Post-TP reanalysis active — actionable alerts suppressed."
            )
            continue

        if a.action not in ("BUY", "SELL"):
            # Do NOT clear the lock on WAIT — the market briefly returning WAIT
            # between two candles of the same direction is normal oscillation,
            # not a genuine signal reset. Clearing here caused the bot to
            # re-fire the same SELL/BUY alert every time analysis dipped to WAIT
            # for one cycle. Lock is released only by: trade close/SL/expire, or
            # a confirmed flip to the opposite direction.
            logger.info(f"[{tf}] No signal ({a.action}) — signal lock preserved.")

            # Never send a setup-forming notification from fallback prices.
            # Simulated data is useful for keeping the engine alive, but it is
            # not safe for an actionable market notification.
            if getattr(a, "is_simulated", False):
                logger.warning(
                    f"[{tf}] Setup notification blocked — running on simulated data."
                )
                continue

            forming_dir = _balanced_early_direction(a, analysis_mode)
            if forming_dir:
                await _send_setup_forming_alert(
                    bot,
                    subs,
                    a,
                    tf,
                    forming_dir,
                    state=state,
                    lock_key=state_key,
                    stream_label=stream_label,
                    early_entry_watch=True,
                )
                logger.info(
                    f"[{tf}] Provisional {forming_dir} watch sent — "
                    "confirmed entry still requires price-action confirmation."
                )
            else:
                forming_alert_sent.pop(state_key, None)
                logger.info(
                    f"[{tf}] No confirmed entry — waiting for a confirmed "
                    "pullback, breakout, continuation, or rejection."
                )
            continue

        # Full signal fired — reset the forming-alert state for this TF
        forming_alert_sent.pop(state_key, None)

        # Block simulated data before any entry or momentum-shift notification.
        if getattr(a, "is_simulated", False):
            logger.warning(
                f"[{tf}] Alert BLOCKED — running on simulated data (YF fetch failed). "
                f"Will retry on next scan cycle."
            )
            continue

        if _should_send(state_key, a.action, state=state, account_id=account_id):
            # Warn before the higher-timeframe gate below. A valid reversal
            # must not disappear silently just because it cannot become a new
            # entry while the current trade still owns this timeframe.
            active_trade = next(
                (
                    t for t in _get_active_trades()
                    if t.get("timeframe") == tf
                    and (
                        mode_name != COMBINED_MODE
                        or t.get("mode") == analysis_mode
                    )
                    and t.get("direction") != a.action
                ),
                None,
            )
            if active_trade:
                await _send_momentum_shift_warning(
                    bot, subs, active_trade, tf, a.action,
                    confirmed=True,
                    state=state,
                    lock_key=state_key,
                    stream_label=stream_label,
                )

            # Automatic entries are decided by the selected strategy timeframe.
            # There is no lower-timeframe lock or higher-timeframe alignment
            # requirement before this timeframe can fire.
            choch = getattr(a, "choch", "") or ""
            choch_aligned = (
                (a.action == "BUY" and choch == "BULLISH_CHOCH")
                or (a.action == "SELL" and choch == "BEARISH_CHOCH")
            )

            # Quality gate — A/A+ OR ChoCH structural bypass.
            # Standard path: grade A/A+ + win ≥ 62%.
            # ChoCH bypass: confirmed market structure break + grade B or better
            #   + win ≥ 58% — ChoCH IS the pro signal for early reversal entry.
            #   We allow it even when HTF hasn't caught up yet (ChoCH overrides
            #   the HTF block above, and lowers the win threshold here).
            # Institutional-led path: when the institutional framework is
            # directionally valid and the legacy layer is neutral, the legacy
            # win-rate estimate is intentionally conservative (65 institutional
            # score used to become 50% here).  Treating that derived estimate
            # as a hard blocker contradicted the engine's stated rule that
            # neutral legacy evidence cannot veto valid institutional evidence.
            institutional_lead_quality = (
                getattr(a, "legacy_confirmation", "NEUTRAL") == "NEUTRAL"
                and getattr(a, "confidence_score", 0) >= 60
                and a.setup_quality in scan_cfg.alert_min_grades
            )
            strategy_confirmed = (
                getattr(a, "setup_status", "") == "MODERATE ENTRY"
                and getattr(a, "signal_status", "") == "MODERATE ENTRY"
            )
            is_quality = strategy_confirmed or (
                a.win_probability >= scan_cfg.alert_min_win_probability
                and a.setup_quality in scan_cfg.alert_min_grades
            ) or institutional_lead_quality
            choch_quality = strategy_confirmed or (
                choch_aligned
                and a.win_probability >= max(50, scan_cfg.alert_min_win_probability - 4)
                and a.setup_quality in (*scan_cfg.alert_min_grades, "B")
            )

            if strategy_confirmed:
                logger.info(
                    f"[{tf}] Confirmed {a.action} accepted by the "
                    "mode/timeframe momentum-pullback strategy."
                )
            if not is_quality and not choch_quality:
                logger.info(
                    f"[{tf}] Filtered — quality too low "
                    f"(win={a.win_probability}% grade={a.setup_quality} "
                    f"adx={a.adx:.1f} choch={choch or 'none'}). "
                    f"Need win≥{scan_cfg.alert_min_win_probability}%+"
                    f"{'/'.join(scan_cfg.alert_min_grades)}, institutional "
                    f"score≥60 with neutral legacy evidence, or ChoCH bypass."
                )
                continue
            if institutional_lead_quality and not (
                a.win_probability >= scan_cfg.alert_min_win_probability
                and a.setup_quality in scan_cfg.alert_min_grades
            ):
                logger.info(
                    f"[{tf}] Institutional-led entry accepted — "
                    f"score={a.confidence_score}/100 grade={a.setup_quality}; "
                    "legacy evidence is neutral, not conflicting."
                )

            # Claim synchronously before the first await in pass 2.  A chart
            # upload can take longer than the scheduler interval; without this
            # claim, the next overlapping scan can pass _should_send too.
            pending_signal[state_key] = a.action
            new_signals.append(
                (stream_label, state_key, tf, analysis_mode, a)
            )

    if not new_signals:
        _save_signal_state(account_id, state)
        return

    # ── Pass 2 — fire each timeframe independently, no HTF gate ──────────────
    # Each TF sends its own alert when it has a new signal. No direction filter.
    # Anti-spam is handled by _should_send() above: same direction on same TF
    # is suppressed until the trade closes or reverses.
    async def _process(sig_list: list, direction: str) -> None:
        """Fire alert (confluence or individual) and record state + open trades."""
        # ── Conflicting-trade guard ────────────────────────────────────────────
        # If a TF already has an open trade in the OPPOSITE direction, send a
        # heads-up warning but DO NOT fire the new entry signal.
        # Entering a SELL while a BUY is still open puts the user in two
        # opposing trades simultaneously. The new signal is suppressed until
        # the existing trade resolves (TP or SL hit).
        combined_scan = mode_name == COMBINED_MODE
        all_open = {
            _trade_state_key(t, combined=combined_scan): t
            for t in _get_active_trades()
            if t.get("timeframe")
        }
        clean_signals = []
        for stream_label, state_key, tf, analysis_mode, a in sig_list:
            existing = all_open.get(state_key)
            if existing:
                # An active trade owns its timeframe regardless of direction.
                # Do not send a second entry while the first plan is still
                # being tracked; a direction change gets a single warning.
                pending_signal.pop(state_key, None)
                if existing.get("direction") == direction:
                    logger.info(
                        f"[{tf}] Entry suppressed — active {direction} trade "
                        f"{existing.get('id')} already owns this timeframe."
                    )
                    continue
                # Only send the warning once per TF per shift direction —
                # without this it spams the
                # same message continuously while the trade is open.
                if momentum_shift_warned.get(state_key) != direction:
                    await _send_momentum_shift_warning(
                        bot, subs, existing, tf, direction,
                        confirmed=True,
                        state=state,
                        lock_key=state_key,
                        stream_label=stream_label,
                    )
                else:
                    logger.info(
                        f"[{tf}] Momentum shift already warned ({direction}) — suppressing repeat."
                    )
                # Entry is held back — do not add to clean_signals
                continue

            # Only a new entry needs a complete, still-actionable price plan.
            # Momentum-shift warnings above are informational and must still
            # work with lightweight analysis objects that do not carry entry
            # levels.
            if not _entry_price_is_currently_valid(
                a,
                current_price,
                price_source=exit_quote.get("source", "unavailable"),
                symbol=exit_quote.get("symbol", "UNKNOWN"),
            ):
                pending_signal.pop(state_key, None)
                logger.warning(
                    "[%s] Entry withheld — live price %.2f is no longer "
                    "between the entry plan's stop and first target.",
                    tf,
                    current_price,
                )
                continue
            clean_signals.append(
                (stream_label, state_key, tf, analysis_mode, a)
            )

        sig_list = clean_signals
        if not sig_list:
            # Momentum-shift warnings may have been sent in pass 1 even though
            # the active opposite trade prevents an entry in pass 2. Persist
            # their dedupe lock and Telegram message ID before exiting.
            _save_signal_state(account_id, state)
            return

        claimed_keys = {state_key for _, state_key, _, _, _ in sig_list}

        # Persist each plan before sending its entry alert.  Previously the
        # alert was sent first and open_trade() ran afterward; a malformed
        # target ladder or any persistence failure could therefore tell the
        # user to enter a trade that /active could never show.
        created_trades: dict[str, dict] = {}
        stream_cfg = (
            mode_cfg
            if not combined_scan
            else MODES[sig_list[0][3]]
        )
        for stream_label, state_key, tf, analysis_mode, a in sig_list:
            try:
                mode_profile = resolve_momentum_pullback_profile(
                    MODES[analysis_mode], tf
                )
                analysis_atr = _safe_float(
                    getattr(a, "atr", 0.0), 0.0
                )
                if analysis_atr <= 0:
                    raise ValueError(
                        "ATR is unavailable for the structural target-spacing guard."
                    )
                analysis_report = (
                    getattr(a, "institutional_report", {}) or {}
                )
                decision_summary = (
                    analysis_report.get("decision_summary", {}) or {}
                )
                reference_target_rrs = (
                    analysis_report.get("reference_spread_target_rrs", {}) or {}
                )
                opened = trade_tracker.open_trade(
                    direction=a.action, entry=a.entry, sl=a.stop_loss,
                    tp1=a.tp1, tp2=a.tp2, timeframe=tf,
                    confidence=a.confidence, rr_ratio=a.rr_ratio,
                    tp3=getattr(a, "tp3", None),
                    atr=getattr(a, "atr", 0.0),
                    mode=analysis_mode,
                    limit_entry=(
                        getattr(a, "entry_zone_price", 0.0)
                        or getattr(a, "limit_entry", 0.0)
                    ),
                    waiting_for_entry=bool(
                        getattr(a, "waiting_for_entry", False)
                    ),
                    invalidation_level=getattr(a, "invalidation", None),
                    minimum_rr=(
                        analysis_report
                        .get("mode_rules", {})
                        .get("minimum_target_rr")
                    ),
                    minimum_target_gap=(
                        analysis_atr
                        * float(mode_profile.minimum_target_room_atr)
                    ),
                    reference_spread=decision_summary.get(
                        "observed_market_spread"
                    ),
                    reference_spread_status=decision_summary.get(
                        "spread_filter_status", "unavailable"
                    ),
                    reference_spread_rr=reference_target_rrs.get("TP1"),
                    stop_widened_to_atr_floor=bool(
                        decision_summary.get("stop_widened_to_atr_floor", False)
                    ),
                    account_id=account_id,
                    allow_same_timeframe_mode=combined_scan,
                )
            except Exception as e:
                opened = False
                logger.error(f"Trade open failed before alert ({tf}): {e}")
            if not opened:
                # Roll back any earlier plans in a grouped signal. Never send
                # only part of a confluence bundle.
                for created in created_trades.values():
                    trade_tracker.cancel_trade(created["id"], account_id)
                for claimed_key in claimed_keys:
                    pending_signal.pop(claimed_key, None)
                logger.warning(
                    f"[{direction}] Entry alert withheld — trade plan could not "
                    f"be persisted for {tf}."
                )
                _save_signal_state(account_id, state)
                return
            persisted = next(
                (
                    trade for trade in trade_tracker.get_all_trades(account_id)
                    if trade.get("timeframe") == tf
                    and trade.get("status") in ("open", "waiting_for_entry")
                    and trade.get("direction") == direction
                    and trade.get("opened_at", 0) > time.time() - 10
                ),
                None,
            )
            if not persisted:
                for created in created_trades.values():
                    trade_tracker.cancel_trade(created["id"], account_id)
                pending_signal.clear()
                logger.error(
                    f"[{direction}] Entry alert withheld — persisted trade "
                    f"could not be re-read for {tf}."
                )
                _save_signal_state(account_id, state)
                return
            created_trades[state_key] = persisted

        # The plans now exist before Telegram I/O.  If delivery fails for all
        # recipients, remove only these untouched records so the next scan can
        # retry without leaving a ghost position in /active.
        delivered = False
        delivered_signals = []
        if len(sig_list) >= stream_cfg.confluence_min_tfs:
            try:
                delivered = await _fire_confluence(
                    bot,
                    subs,
                    [(tf, a) for _, _, tf, _, a in sig_list],
                    direction,
                )
            except Exception as e:
                logger.error(f"[{direction}] Confluence alert delivery failed: {e}")
                delivered = False
            if delivered:
                delivered_signals = list(sig_list)
        else:
            for stream_label, state_key, tf, analysis_mode, a in sig_list:
                try:
                    delivered_for_tf = await _fire_signal(
                        bot, subs, a, tf, alert_label=stream_label
                    )
                except Exception as e:
                    logger.error(f"[{tf}] Entry alert delivery failed: {e}")
                    delivered_for_tf = False
                if delivered_for_tf:
                    delivered_signals.append(
                        (stream_label, state_key, tf, analysis_mode, a)
                    )
            delivered = bool(delivered_signals)

        # Do not lock a timeframe or keep a tracked trade when Telegram did
        # not accept that timeframe's alert.
        delivered_keys = {
            state_key for _, state_key, _, _, _ in delivered_signals
        }
        for state_key in claimed_keys - delivered_keys:
            pending_signal.pop(state_key, None)
            created = created_trades.get(state_key)
            if created:
                trade_tracker.cancel_trade(created["id"], account_id)
        if not delivered_signals:
            for state_key in claimed_keys:
                pending_signal.pop(state_key, None)
            logger.warning(
                f"[{direction}] Alert not delivered; rolled back persisted "
                "trade plans and leaving signal state unlocked for retry."
            )
            _save_signal_state(account_id, state)
            return
        sig_list = delivered_signals

        now_ts = time.time()
        for stream_label, state_key, tf, analysis_mode, a in sig_list:
            active_signal[state_key] = direction
            tf_last_fired[state_key] = now_ts
            try:
                invalidate_cache(tf)
                pending_signal.pop(state_key, None)
            except Exception as e:
                pending_signal.pop(state_key, None)
                logger.error(f"Post-alert state update failed ({tf}): {e}")
        _save_signal_state(account_id, state)

    # Group by stream and direction.  In combined mode the Scalp and Interval
    # streams must stay separate so one can never become the other's confluence
    # alert or suppress its delivery.
    grouped: dict[tuple[str, str], list] = {}
    for signal in new_signals:
        grouped.setdefault((signal[0], signal[4].action), []).append(signal)
    for (stream_label, direction), signals in grouped.items():
        await _process(signals, direction)


async def check_open_trades_fast(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check open trades from a fresh spot quote without running analysis.

    The normal alert scan also checks exits, but it can be occupied by OHLCV,
    analysis, chart generation, or Telegram work.  This lightweight job keeps
    SL/TP detection responsive while leaving entry analysis on its existing
    cadence.  Verified candle extremes remain the responsibility of the full
    scan; this path is live-spot evidence only.
    """
    if _fast_exit_lock.locked():
        logger.info("Fast exit scan skipped — previous fast scan is still running.")
        return

    async with _fast_exit_lock:
        subscribers = _load()
        if not subscribers:
            return

        bot = context.application.bot
        for account_id in sorted(subscribers):
            _suppress_expired_lifecycle_notifications(account_id)

        await _notify_twelve_data_health(bot, subscribers)

        from src.market_hours import market_status

        if not market_status()["is_open"]:
            return

        # These messages describe already-recorded state transitions; they do
        # not depend on a fresh quote, so network outages do not block retries.
        for account_id in sorted(subscribers):
            await _retry_pending_lifecycle_notifications(
                bot, {account_id}, account_id
            )

        try:
            # The scheduled exit check must not reuse a quote cached during the
            # previous check; otherwise a brief stop touch can be missed.
            current_price = _safe_float(
                await get_gold_price(force_refresh=True)
            )
        except Exception as error:
            logger.warning("Fast exit scan could not fetch spot price: %s", error)
            await _notify_spot_quote_health(
                bot, subscribers, available=False
            )
            return
        if current_price <= 0:
            logger.warning("Fast exit scan skipped — live spot unavailable.")
            await _notify_spot_quote_health(
                bot, subscribers, available=False
            )
            return
        await _notify_spot_quote_health(
            bot, subscribers, available=True
        )
        exit_quote = get_cached_gold_quote(current_price)

        for account_id in sorted(subscribers):
            state = _load_account_state(account_id)
            active_trades = trade_tracker.get_active_trades(account_id)
            if not active_trades:
                continue

            async with _trade_exit_lock:
                events = trade_tracker.check_trades(
                    current_price,
                    account_id=account_id,
                    bid=exit_quote.get("bid"),
                    ask=exit_quote.get("ask"),
                    symbol=exit_quote.get("symbol", "XAU/USD"),
                    price_source=exit_quote.get("source", "unavailable"),
                )

            subs = {account_id}
            event_ids: set[str] = set()
            combined = get_user_mode(account_id) == COMBINED_MODE
            for event in events:
                trade = event.get("trade") or {}
                trade_id = str(trade.get("id") or "")
                if trade_id:
                    event_ids.add(trade_id)
                if event.get("event") == "EXPIRED":
                    state_key = _trade_state_key(trade, combined=combined)
                    trade_tracker.suppress_lifecycle_notification(
                        trade_id,
                        "EXPIRED",
                        "Expired plans release their signal lock without a Telegram alert.",
                        account_id,
                    )
                    clear_signal_lock(
                        state_key, state=state, account_id=account_id
                    )
                    continue

                event_name = event.get("event", "")
                if event_name in _LIFECYCLE_EVENTS:
                    await _send_lifecycle_notification(
                        bot,
                        subs,
                        trade,
                        event_name,
                        account_id,
                    )
                else:
                    await _send_verified_result_event(
                        bot,
                        subs,
                        trade,
                        event_name,
                        event.get("exit_price", current_price),
                        account_id,
                    )

                if not trade_tracker.is_active_trade(trade):
                    event_name = event.get("event", "")
                    state_key = _trade_state_key(trade, combined=combined)
                    is_loss = event_name in ("SL", "TP1_SL")
                    is_final_target = event_name in ("TP3", "TP1_FINAL")
                    cooldown_until = clear_signal_lock(
                        state_key,
                        after_sl=is_loss,
                        after_tp=is_final_target,
                        state=state,
                        account_id=account_id,
                    )
                    if is_loss and cooldown_until and trade_id:
                        period = _TF_PERIOD_SECONDS.get(
                            trade.get("timeframe", ""),
                            _DEFAULT_TF_PERIOD_SECONDS,
                        )
                        if trade_tracker.mark_cooldown_notification_pending(
                            trade_id,
                            cooldown_until,
                            _SL_COOLDOWN_CANDLES * period,
                            account_id,
                        ):
                            await _send_sl_cooldown_notification(
                                bot, subs, trade, event_name, account_id
                            )

            # Retry terminal-result or cooldown notices that could not be
            # delivered on an earlier fast or full scan.
            for pending_trade in trade_tracker.get_pending_result_notifications(
                account_id
            ):
                pending_id = str(pending_trade.get("id") or "")
                if pending_id and pending_id not in event_ids:
                    pending_event = _pending_result_event(pending_trade)
                    if pending_event:
                        await _send_verified_result_event(
                            bot,
                            subs,
                            pending_trade,
                            pending_event,
                            _safe_float(
                                pending_trade.get("sl")
                                or pending_trade.get("entry")
                                or current_price
                            ),
                            account_id,
                        )

            for pending_trade in trade_tracker.get_pending_cooldown_notifications(
                account_id
            ):
                pending_id = str(pending_trade.get("id") or "")
                if pending_id and pending_id not in event_ids:
                    pending_event = (
                        "TP1_SL"
                        if pending_trade.get("status") == "tp1_sl_hit"
                        else "SL"
                    )
                    await _send_sl_cooldown_notification(
                        bot, subs, pending_trade, pending_event, account_id
                    )

            _save_signal_state(account_id, state)


async def check_and_alert(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run one alert scan at a time.

    The scheduler interval is intentionally short, but analysis and chart
    delivery are network-bound.  Serializing scans prevents duplicate entry
    claims while preserving the fast polling cadence when a scan is quick.
    """
    if _scan_lock.locked():
        logger.info("Alert scan skipped — previous scan is still running.")
        return
    async with _scan_lock:
        subscribers = _load()
        if not subscribers:
            logger.info("Alert scan: no subscribers.")
            return
        await _notify_twelve_data_health(
            context.application.bot, subscribers
        )
        from src.market_hours import market_status
        global _prev_market_open, _open_notif_sent_at, _close_notif_sent_at
        status = market_status()
        now_open = status["is_open"]
        now_ts = time.time()
        if _prev_market_open is not None:
            if (
                not _prev_market_open
                and now_open
                and (now_ts - _open_notif_sent_at) > NOTIF_COOLDOWN
            ):
                _open_notif_sent_at = now_ts
                await _send_market_open_notification(
                    context.application.bot, subscribers
                )
            elif (
                _prev_market_open
                and not now_open
                and (now_ts - _close_notif_sent_at) > NOTIF_COOLDOWN
            ):
                _close_notif_sent_at = now_ts
                await _send_market_close_notification(
                    context.application.bot, subscribers
                )
        _prev_market_open = now_open
        # Sequential account scans avoid read/modify/write races in the JSON
        # trade store while each account still gets its own independent scan,
        # locks, trades, mode, and targeted notifications.
        for account_id in sorted(subscribers):
            try:
                await _check_and_alert_once(
                    context,
                    account_id=account_id,
                    state=_load_account_state(account_id),
                    respect_scan_cadence=True,
                )
            except Exception:
                logger.error(
                    "Alert scan failed for account %s", account_id, exc_info=True
                )
        await _notify_twelve_data_health(
            context.application.bot, subscribers
        )


def _determine_htf_bias(analyses: list, timeframes: list) -> str:
    """
    Determine the master trend direction from H4 alone.

    Rules:
      - H4 BUY  → BUY  (only send BUY signals on lower TFs)
      - H4 SELL → SELL (only send SELL signals on lower TFs)
      - H4 WAIT → WAIT (no clear trend, suppress all)
      - H4 WAIT → WAIT (no directional read)

    Returns 'BUY', 'SELL', or 'WAIT'.
    """
    tf_map = {
        tf: a for tf, a in zip(timeframes, analyses)
        if a is not None and not isinstance(a, Exception)
    }
    h4_action = tf_map["H4"].action if "H4" in tf_map else "WAIT"
    return h4_action if h4_action in ("BUY", "SELL") else "WAIT"


async def _safe_analyze(tf: str, mode: str | None = None):
    try:
        # Keep automatic entries consistent with /analyze. The complete
        # Daily → H4 → H1 → M15 analysis must be the same source of truth
        # for both manual reports and background notifications.
        return await analyze(tf, mode=mode)
    except Exception as e:
        logger.error(f"Alert scan — analysis failed for {tf}: {e}")
        return None


async def _send_trade_reminder_once(
    context: ContextTypes.DEFAULT_TYPE,
    account_id: int | None = None,
    state: AccountAlertState | None = None,
) -> None:
    """
    Runs every 10 minutes. Sends timeframe-scaled milestone reminders:
      • ~1 candle — missed-alert nudge (only if price still near entry)
      • ~2.5 candles — trade-still-running update with live P&L
      • ~6 candles — long-running trade update with live P&L
    Each milestone fires at most once per trade.
    """
    from src.market_hours import market_status

    status = market_status()
    if not status["is_open"]:
        logger.info(
            "Trade reminder scan skipped — %s.", status["status_text"]
        )
        return

    if account_id is not None:
        state = state or _load_account_state(account_id)
        open_trades = trade_tracker.get_active_trades(account_id)
        subs = {account_id}
        reminded_trade_ids = state.reminded_trade_ids
    else:
        open_trades = trade_tracker.get_active_trades()
        subs = _load()
        reminded_trade_ids = _reminded_trade_ids

    if not open_trades:
        return

    if not subs:
        return

    try:
        current_price = _safe_float(await get_gold_price())
    except Exception as e:
        logger.warning(f"Reminder — could not fetch price: {e}")
        return
    if current_price <= 0:
        logger.warning(
            "Reminder — live price unavailable; leaving reminder milestones "
            "available for the next run."
        )
        return

    now = time.time()
    for trade in open_trades:
        trade_id  = str(trade.get("id") or "")
        opened_at = _safe_float(trade.get("opened_at"))
        age_secs  = now - opened_at
        entry     = _safe_float(trade.get("entry"))
        direction = trade.get("direction", "")
        tf        = trade.get("timeframe", "")
        stream_label = _stream_alert_label(trade.get("mode"))
        sl        = _safe_float(trade.get("sl"))
        tp1       = _safe_float(trade.get("tp1"))
        tp2       = _safe_float(trade.get("tp2")) if trade.get("tp2") is not None else None
        tp3       = _safe_float(trade.get("tp3")) if trade.get("tp3") is not None else None
        conf      = _safe_float(trade.get("confidence"))

        if (
            not trade_id
            or opened_at <= 0
            or entry <= 0
            or sl <= 0
            or tp1 <= 0
            or direction not in ("BUY", "SELL")
            or not tf
        ):
            logger.warning(
                f"[REMINDER] Skipping malformed open trade "
                f"{trade_id or '<missing id>'}."
            )
            continue

        if trade_id not in reminded_trade_ids:
            reminded_trade_ids[trade_id] = set()
        sent_milestones = reminded_trade_ids[trade_id]
        reminder_sent_this_run = False

        sl_dist = abs(entry - sl)
        rr1 = abs(tp1 - entry) / sl_dist if sl_dist > 0 and tp1 else 0.0
        rr3 = abs(tp3 - entry) / sl_dist if sl_dist > 0 and tp3 else 0.0

        dir_emoji = "🟢" if direction == "BUY" else "🔴"

        for label, min_age, max_age, require_near in _reminder_milestones(tf):
            if label in sent_milestones:
                continue
            if age_secs < min_age:
                continue
            if reminder_sent_this_run:
                break

            entry_reachable = (
                entry > 0
                and abs(current_price - entry) / entry <= 0.0015
            )

            # The first milestone is specifically a missed-entry nudge.  If
            # price has already moved away, do not send a confusing "missed
            # alert" telling the trader not to chase.  Mark the milestone as
            # handled so the same stale entry is not reconsidered every ten
            # minutes.  Later milestones are status updates and still send.
            if require_near and not entry_reachable:
                sent_milestones.add(label)
                if account_id is not None:
                    _save_signal_state(account_id, state)
                logger.info(
                    f"[REMINDER:{label}] {direction} {tf} skipped — "
                    f"price moved away from entry ({entry:,.2f} → "
                    f"{current_price:,.2f})"
                )
                continue

            age_min = int(age_secs // 60)
            age_str = f"{age_min}m" if age_min < 60 else f"{age_min // 60}h {age_min % 60}m"

            # Live P&L for update milestones
            if direction == "BUY":
                pnl = current_price - entry
            else:
                pnl = entry - current_price
            pnl_sign = "+" if pnl >= 0 else ""
            pnl_note = f"P&L  : {pnl_sign}{pnl:,.1f} pts ({'in profit ✅' if pnl >= 0 else 'in loss ⚠️'})\n"

            # Detect post-TP1 retrace — affects what we show in the message
            tp1_was_hit     = trade.get("tp1_hit", False)
            tp1_retrace_warning = ""
            if tp1_was_hit:
                if direction == "BUY" and current_price <= entry:
                    tp1_retrace_warning = (
                        f"\n⚠️ <b>TP1 was hit but price has since fallen below entry.</b>\n"
                        f"   Trade remains open; original SL at {sl:,.2f} "
                        f"and TP2/TP3 targets are still active.\n"
                    )
                elif direction == "SELL" and current_price >= entry:
                    tp1_retrace_warning = (
                        f"\n⚠️ <b>TP1 was hit but price has since risen above entry.</b>\n"
                        f"   Trade remains open; original SL at {sl:,.2f} "
                        f"and TP2/TP3 targets are still active.\n"
                    )

            # A retrace to entry does not close the remaining position: its
            # original SL and remaining targets stay active after TP1.
            tp2_line = f"TP2  : <b>{tp2:,.2f}</b>\n" if tp2 else ""
            tp3_line = f"TP3  : <b>{tp3:,.2f}</b>  (1:{rr3:.2f})\n" if tp3 else ""

            if label == "entry":
                header = f"⚠️ <b>MISSED ALERT — ENTRY STILL OPEN</b>"
                subtext = f"Fired {age_str} ago — entry still reachable\n"
                pnl_note = ""   # no P&L at the first-candle reminder
            elif label == "update_2x":
                header = f"📊 <b>TRADE UPDATE — {direction} STILL RUNNING</b>"
                subtext = f"Opened {age_str} ago\n"
            else:  # 6h
                header = f"🕐 <b>LONG-RUNNING TRADE — {direction} XAU/USD {tf}</b>"
                subtext = f"Open for {age_str} — still watching for TP/SL\n"

            text = (
                f"{stream_label + ' ALERT  |  ' if stream_label else ''}{header}\n"
                f"{'─' * 30}\n"
                f"{dir_emoji} <b>{direction}  XAU/USD  {tf}</b>  |  Conf {conf}%\n"
                f"{subtext}"
                f"{'─' * 30}\n"
                f"Entry : <b>{entry:,.2f}</b>  (now {current_price:,.2f})\n"
                f"{pnl_note}"
                f"SL   : <b>{sl:,.2f}</b>\n"
                f"TP1  : <b>{tp1:,.2f}</b>  {'✅ hit' if tp1_was_hit else f'(1:{rr1:.2f})'}\n"
                f"{tp2_line}"
                f"{tp3_line}"
                f"{tp1_retrace_warning}"
                f"{'─' * 30}\n"
                f"Use /active to track live.  Use /signal for latest scan."
            )

            dead, delivered = await _broadcast_text(
                context.bot, subs, text, return_result=True
            )
            if dead:
                subs -= dead
                _remove_dead_subscribers(dead)

            if delivered:
                sent_milestones.add(label)
                if account_id is not None:
                    _save_signal_state(account_id, state)
                reminder_sent_this_run = True
                logger.info(
                    f"[REMINDER:{label}] {direction} {tf} @ {entry:.2f} — "
                    f"age={age_str}, price={current_price:.2f}, sent to {len(subs)} sub(s)"
                )
            else:
                logger.warning(
                    f"[REMINDER:{label}] {direction} {tf} was not delivered — "
                    "leaving milestone available for retry."
                )
                # Do not attempt later milestones in the same run when the
                # current send failed; that would turn one Telegram outage
                # into a burst of duplicate reminder attempts.
                break


async def send_trade_reminder_for_accounts(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Deliver reminders only to the account that owns each open trade."""
    subscribers = _load()
    for account_id in sorted(subscribers):
        try:
            await _send_trade_reminder_once(
                context,
                account_id=account_id,
                state=_load_account_state(account_id),
            )
        except Exception:
            logger.error(
                "Reminder scan failed for account %s", account_id, exc_info=True
            )


async def send_trade_reminder(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Backward-compatible helper for callers that explicitly use legacy state.

    The production job uses send_trade_reminder_for_accounts; this wrapper is
    retained for older maintenance scripts and tests that populate unassigned
    records directly.
    """
    await _send_trade_reminder_once(context)


# Do not load the legacy global signal-state namespace on startup. Production
# scans use _load_account_state(chat_id), so loading this file would reintroduce
# one user's locks into every account. The legacy helpers remain available only
# to explicit maintenance/test callers.
