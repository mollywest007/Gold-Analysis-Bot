import asyncio
import logging
from telegram import Update
from telegram.ext import ContextTypes, CallbackQueryHandler, Application

from src.analysis import analyze
from src.market_hours import market_closed_message, market_status
from src.utils.formatting import (
    analysis_card, signal_card, trend_card, levels_card,
    outlook_card, recommend_card, multi_timeframe_card, welcome_text, help_text,
)
from src.utils.keyboards import (
    alerts_keyboard, settings_keyboard, main_menu_keyboard, refresh_keyboard,
)
from src.alerts import is_registered, register_user, unregister_user
from src.user_preferences import (
    COMBINED_MODE,
    get_mode as get_user_mode,
    get_mode_config as get_user_mode_config,
    get_combined_timeframes,
    get_timeframe as get_user_timeframe,
    set_mode as set_user_mode,
    set_combined_timeframe,
    set_timeframe as set_user_timeframe,
)
from src.message_replacement import clear_previous, remember_message

logger = logging.getLogger(__name__)


async def _prepare_callback_panel(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    slot: str,
    message,
) -> None:
    """Keep the callback's current card and remove older copies of its panel."""
    message_id = getattr(message, "message_id", None)
    await clear_previous(
        context.bot,
        chat_id,
        slot,
        keep_message_id=int(message_id) if message_id is not None else None,
    )
    await remember_message(chat_id, slot, message)


async def _track_callback_message(
    chat_id: int, slot: str, message
) -> None:
    await remember_message(chat_id, slot, message)


def _get_tf(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> str:
    cfg = get_user_mode_config(chat_id)
    selected = context.user_data.get("timeframe")
    return selected if selected in cfg.scan_timeframes else get_user_timeframe(chat_id)


def _scan_timeframes(chat_id: int) -> list[str]:
    mode = get_user_mode(chat_id)
    if mode == COMBINED_MODE:
        combined = get_combined_timeframes(chat_id)
        return [combined["scalp"], combined["interval"]]
    return list(get_user_mode_config(chat_id).scan_timeframes)


def _analysis_specs(chat_id: int) -> list[tuple[str, str]]:
    """Return the selected engine mode/timeframe for manual analysis."""
    mode = get_user_mode(chat_id)
    if mode == COMBINED_MODE:
        combined = get_combined_timeframes(chat_id)
        return [
            ("scalp", combined["scalp"]),
            ("intraday", combined["interval"]),
        ]
    return [(mode, get_user_timeframe(chat_id))]


def _analysis_mode_for_timeframe(chat_id: int, timeframe: str) -> str:
    """Resolve the selected stream profile for a single-timeframe analysis."""
    mode = get_user_mode(chat_id)
    if mode != COMBINED_MODE:
        return mode
    combined = get_combined_timeframes(chat_id)
    if timeframe == combined["scalp"]:
        return "scalp"
    if timeframe == combined["interval"]:
        return "intraday"
    raise ValueError(
        f"{timeframe} is not selected in either stream of combined mode."
    )


def _settings_text(chat_id: int, cfg, *, change: str = "") -> str:
    if cfg.name == COMBINED_MODE:
        combined = get_combined_timeframes(chat_id)
        return (
            "<b>Settings</b>\n\n"
            f"Analysis Mode: <b>{cfg.emoji} {cfg.label}</b>\n"
            f"{cfg.description}\n\n"
            f"Scalp alerts timeframe: <b>{combined['scalp']}</b>\n"
            f"Intra-hour alerts timeframe: <b>{combined['interval']}</b>\n\n"
            f"{change}"
            "Both alert streams run simultaneously. "
            "Select the timeframe for each stream independently below."
        )
    return (
        "<b>Settings</b>\n\n"
        f"{change}"
        f"Mode: <b>{cfg.emoji} {cfg.label}</b>\n"
        f"Current timeframe: <b>{get_user_timeframe(chat_id)}</b>\n\n"
        "Select a timeframe to update your default analysis window."
    )


def _closed_text() -> str:
    return market_closed_message()


def _is_open() -> bool:
    return market_status()["is_open"]


_MARKET_REFRESH_COMMANDS = frozenset(
    {"active", "chart", "analyze", "signal", "trend", "levels", "outlook", "recommend"}
)


def _invalidate_refresh_market_data(command: str, timeframe: str = "all") -> None:
    """Refresh the live snapshot without blocking on a full history download.

    Manual cards should respond to the current quote immediately.  Candle
    history is refreshed by its short timeframe-aware TTL and the background
    cache job; deleting it here forced every button tap through a slower
    provider request without making the current in-progress candle more
    reliable.
    """
    from src.analysis.market_data import invalidate_price_cache

    if command in _MARKET_REFRESH_COMMANDS:
        # A fresh quote updates the displayed price and the current entry
        # distance immediately.  The candle cache remains available so the
        # card does not wait on a full provider download on every tap.
        invalidate_price_cache()


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    chat_id = update.effective_chat.id

    # ── Main dashboard navigation ─────────────────────────────────────────────
    if data.startswith("menu:"):
        action = data.split(":", 1)[1]
        if action == "home":
            await query.answer()
            from_user = getattr(query, "from_user", None)
            name = getattr(from_user, "first_name", None) or "Trader"
            try:
                await query.edit_message_text(
                    welcome_text(name),
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            return

        if action == "help":
            await query.answer()
            await query.edit_message_text(
                help_text(),
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        if action == "alerts":
            await query.answer()
            is_on = is_registered(chat_id)
            state_text = "ON" if is_on else "OFF"
            await query.edit_message_text(
                f"<b>Automatic alerts: {state_text}</b>\n\n"
                "Choose whether to receive automatic gold-analysis alerts. "
                "Replies to your commands remain available when alerts are off.",
                parse_mode="HTML",
                reply_markup=alerts_keyboard(is_on),
            )
            return

        if action == "settings":
            await query.answer()
            cfg = get_user_mode_config(chat_id)
            combined = get_combined_timeframes(chat_id) if cfg.name == COMBINED_MODE else None
            await query.edit_message_text(
                _settings_text(chat_id, cfg),
                parse_mode="HTML",
                reply_markup=settings_keyboard(
                    _get_tf(context, chat_id),
                    cfg.name,
                    combined_timeframes=combined,
                ),
            )
            return

        command = {
            "analyze": "analyze",
            "confirmation": "analyze",
            "signal": "signal",
            "trend": "trend",
            "levels": "levels",
            "outlook": "outlook",
            "recommend": "recommend",
        }.get(action)
        if command:
            data = f"{command}:{_get_tf(context, chat_id)}"
        elif action in {"active", "history", "news", "chart"}:
            data = f"refresh:{action}:all"
        else:
            await query.answer("That menu option isn’t available.", show_alert=True)
            return

    # ── Explicit automatic-alert controls ──────────────────────────────────────
    if data in ("alerts:on", "alerts:off", "alerts:status"):
        chat_id = update.effective_chat.id
        await _prepare_callback_panel(context, chat_id, "alerts", query.message)
        if data == "alerts:on":
            register_user(chat_id)
            await query.answer("Automatic alerts are now enabled.")
        elif data == "alerts:off":
            unregister_user(chat_id)
            await query.answer("Automatic alerts are now disabled.")
        else:
            await query.answer()

        is_on = is_registered(chat_id)
        state_text = "ON" if is_on else "OFF"
        await query.edit_message_text(
            f"<b>Automatic alerts: {state_text}</b>\n\n"
            "Select the alert preference you require. Your choice will be saved immediately.\n\n"
            "You will continue to receive responses to commands while automatic alerts are disabled.",
            parse_mode="HTML",
            reply_markup=alerts_keyboard(is_on),
        )
        return

    # ── Timeframe settings (always available) ─────────────────────────────────
    if data.startswith("set_tf:"):
        await query.answer()
        await _prepare_callback_panel(context, chat_id, "settings", query.message)
        tf = data.split(":")[1]
        cfg = get_user_mode_config(chat_id)
        if tf not in cfg.scan_timeframes:
            await query.answer(
                f"{tf} is not available in {cfg.label} Mode.",
                show_alert=True,
            )
            return
        set_user_timeframe(chat_id, tf)
        context.user_data["timeframe"] = tf
        text = (
            "<b>Settings</b>\n\n"
            f"Timeframe updated: <b>{tf}</b>\n"
            f"Mode: <b>{cfg.emoji} {cfg.label}</b>\n\n"
            "Select a timeframe to update your default analysis window."
        )
        await query.edit_message_text(
            text, parse_mode="HTML",
            reply_markup=settings_keyboard(tf, cfg.name),
        )
        return

    if data.startswith("set_combo_tf:"):
        await query.answer()
        await _prepare_callback_panel(context, chat_id, "settings", query.message)
        _, stream, tf = data.split(":", 2)
        try:
            set_combined_timeframe(chat_id, stream, tf)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        cfg = get_user_mode_config(chat_id)
        combined = get_combined_timeframes(chat_id)
        context.user_data["timeframe"] = combined["scalp"]
        await query.edit_message_text(
            _settings_text(
                chat_id,
                cfg,
                change=f"{stream.title()} alert timeframe updated successfully: <b>{tf}</b>\n\n",
            ),
            parse_mode="HTML",
            reply_markup=settings_keyboard(
                combined["scalp"],
                cfg.name,
                combined_timeframes=combined,
            ),
        )
        return

    if data.startswith("set_mode:"):
        await query.answer()
        await _prepare_callback_panel(context, chat_id, "settings", query.message)
        mode_name = data.split(":", 1)[1]
        try:
            cfg = set_user_mode(chat_id, mode_name)
        except ValueError:
            await query.answer("Unknown analysis mode.", show_alert=True)
            return
        # set_mode persists the previous timeframe when it is valid in the new
        # mode, otherwise it selects that mode's preferred timeframe.
        selected_tf = get_user_timeframe(chat_id)
        context.user_data["timeframe"] = selected_tf
        if cfg.name == COMBINED_MODE:
            combined = get_combined_timeframes(chat_id)
            text = (
                f"{_settings_text(chat_id, cfg)}\n\n"
                f"{cfg.tip}"
            )
            keyboard = settings_keyboard(
                selected_tf, cfg.name, combined_timeframes=combined
            )
        else:
            text = (
                "<b>Settings</b>\n\n"
                f"Analysis Mode: <b>{cfg.emoji} {cfg.label}</b>\n"
                f"{cfg.description}\n\n"
                f"Current timeframe: <b>{selected_tf}</b>\n"
                f"Scans: <b>{', '.join(cfg.scan_timeframes)}</b>\n\n"
                f"{cfg.tip}"
            )
            keyboard = settings_keyboard(selected_tf, cfg.name)
        await query.edit_message_text(
            text, parse_mode="HTML",
            reply_markup=keyboard,
        )
        return

    # ── Back / navigation ─────────────────────────────────────────────────────
    if data in ("back:main", "settings:back"):
        await query.answer()
        await _prepare_callback_panel(context, chat_id, "settings", query.message)
        tf  = _get_tf(context, chat_id)
        ms  = market_status()
        mkt_status = "OPEN" if ms["is_open"] else "CLOSED"
        text = (
            f"Market: <b>{mkt_status}</b> — {ms['note']}\n\n"
            f"Mode: <b>{get_user_mode_config(chat_id).label}</b>\n"
            f"Timeframe: <b>{tf}</b>\n\n"
            "Choose an action from the dashboard."
        )
        try:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=main_menu_keyboard()
            )
        except Exception:
            pass   # message may be identical — Telegram rejects no-op edits
        return

    # ── Ignore header-only buttons ─────────────────────────────────────────────
    if data in ("settings:tf_header", "settings:mode_header"):
        await query.answer()
        return

    # ── Refresh buttons ────────────────────────────────────────────────────────
    if data.startswith("refresh:"):
        parts = data.split(":")          # ["refresh", command, tf]
        command = parts[1] if len(parts) > 1 else ""
        tf_arg  = parts[2] if len(parts) > 2 else _get_tf(context, chat_id)
        tf      = tf_arg if tf_arg != "all" else _get_tf(context, chat_id)
        kb = refresh_keyboard(command, tf_arg)
        # Always answer the query first so Telegram never shows a frozen button
        await query.answer()
        _invalidate_refresh_market_data(command, tf)
        await _prepare_callback_panel(context, chat_id, command, query.message)

        _unchanged = False
        try:
            # ── Commands available 24/7 (no market-open check) ────────────────
            if command == "active":
                from src import trade_tracker
                from src.analysis.market_data import get_gold_price
                from src.utils.formatting import active_trades_card
                try:
                    price = await get_gold_price()
                except Exception:
                    price = 0.0
                # Refresh the persisted position snapshot after the network
                # wait so this panel cannot render a pre-update entry record.
                open_trades = trade_tracker.get_active_trades_for_account(
                    chat_id,
                    mode=get_user_mode(chat_id),
                    timeframe=_get_tf(context, chat_id),
                )
                await query.edit_message_text(
                    active_trades_card(open_trades, price), parse_mode="HTML", reply_markup=kb
                )

            elif command == "news":
                from src.news import fetch_gold_news
                from src.utils.formatting import news_card
                items = await fetch_gold_news()
                await query.edit_message_text(
                    news_card(items), parse_mode="HTML", reply_markup=kb
                )

            elif command == "history":
                from src import trade_tracker
                from src.utils.formatting import history_card
                trades = trade_tracker.get_all_trades(chat_id)
                stats  = trade_tracker.get_stats(chat_id)
                await query.edit_message_text(
                    history_card(trades, stats), parse_mode="HTML", reply_markup=kb
                )

            elif command == "backtest":
                from src.analysis.backtest import (
                    format_backtest_report,
                    run_historical_backtest,
                )
                from src.handlers.commands import _analysis_specs

                await query.edit_message_text(
                    "Fetching completed real gold candles and replaying your selected mode...",
                    reply_markup=kb,
                )
                try:
                    reports = []
                    for selected_mode, selected_tf in _analysis_specs(chat_id):
                        report = await run_historical_backtest(
                            selected_mode, selected_tf
                        )
                        reports.append(format_backtest_report(report))
                    await query.edit_message_text(
                        "\n\n".join(reports),
                        parse_mode="HTML",
                        reply_markup=refresh_keyboard("backtest", "all"),
                    )
                except Exception as exc:
                    logger.exception(
                        "Historical backtest refresh failed for account %s.",
                        chat_id,
                    )
                    await query.edit_message_text(
                        f"Historical replay unavailable: {exc}",
                        reply_markup=refresh_keyboard("backtest", "all"),
                    )

            elif command == "chart":
                # Re-run engine analysis for the chart TF
                from src.utils.formatting import pro_analysis_card
                await query.edit_message_text(f"Re-analysing {tf}…", reply_markup=kb)
                analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
                a = await analyze(tf, mode=analysis_mode)
                if getattr(a, "is_simulated", False):
                    await query.edit_message_text(
                        "⚠️ <b>DATA UNAVAILABLE</b>\n"
                        "Market data could not be fetched. The chart analysis is "
                        "based on simulated prices and is <b>not reliable</b>.",
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
                    return
                await query.edit_message_text(
                    pro_analysis_card(a), parse_mode="HTML", reply_markup=kb
                )

            else:
                # ── Market-open gate for analysis commands ────────────────────────
                if not _is_open():
                    await query.edit_message_text(_closed_text(), parse_mode="HTML",
                                                  reply_markup=kb)
                elif command == "analyze":
                    await query.edit_message_text(
                        f"Analysing {tf}...", reply_markup=kb
                    )
                    a = await analyze(
                        tf, mode=_analysis_mode_for_timeframe(chat_id, tf)
                    )
                    if getattr(a, "is_simulated", False):
                        await query.edit_message_text(
                            "⚠️ <b>DATA UNAVAILABLE</b>\n"
                            "Market data could not be fetched. This analysis is "
                            "based on simulated prices and is <b>not reliable</b>.\n\n"
                            "Please try again in a few minutes.",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        return
                    from src.utils.formatting import transparent_analysis_cards
                    cards = transparent_analysis_cards(a, account_id=chat_id)
                    await query.edit_message_text(
                        cards[0], parse_mode="HTML", reply_markup=kb
                    )
                    for continuation in cards[1:]:
                        continuation_message = await context.bot.send_message(
                            chat_id=chat_id, text=continuation, parse_mode="HTML"
                        )
                        await _track_callback_message(
                            chat_id, command, continuation_message
                        )

                elif command == "signal":
                    await query.edit_message_text("Scanning for a trade setup...", reply_markup=kb)
                    analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
                    a = await analyze(tf, mode=analysis_mode)
                    if getattr(a, "is_simulated", False):
                        await query.edit_message_text(
                            "⚠️ <b>DATA UNAVAILABLE</b>\n"
                            "Market data could not be fetched. This signal is "
                            "based on simulated prices and is <b>not reliable</b>.",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        return
                    await query.edit_message_text(
                        signal_card(a), parse_mode="HTML", reply_markup=kb
                    )

                elif command == "trend":
                    await query.edit_message_text("Assessing the trend...", reply_markup=kb)
                    analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
                    a = await analyze(tf, mode=analysis_mode)
                    if getattr(a, "is_simulated", False):
                        await query.edit_message_text(
                            "⚠️ <b>DATA UNAVAILABLE</b>\n"
                            "Market data could not be fetched. Trend information is "
                            "not reliable until live OHLCV returns.",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        return
                    await query.edit_message_text(
                        trend_card(a), parse_mode="HTML", reply_markup=kb
                    )

                elif command == "levels":
                    await query.edit_message_text("Calculating key levels...", reply_markup=kb)
                    analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
                    a = await analyze(tf, mode=analysis_mode)
                    if getattr(a, "is_simulated", False):
                        await query.edit_message_text(
                            "⚠️ <b>DATA UNAVAILABLE</b>\n"
                            "Market data could not be fetched. Key levels are "
                            "not reliable until live OHLCV returns.",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        return
                    await query.edit_message_text(
                        levels_card(a), parse_mode="HTML", reply_markup=kb
                    )

                elif command == "outlook":
                    await query.edit_message_text("Generating the market outlook...", reply_markup=kb)
                    analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
                    a = await analyze(tf, mode=analysis_mode)
                    if getattr(a, "is_simulated", False):
                        await query.edit_message_text(
                            "⚠️ <b>DATA UNAVAILABLE</b>\n"
                            "Market data could not be fetched. The outlook is "
                            "not reliable until live OHLCV returns.",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        return
                    await query.edit_message_text(
                        outlook_card(a), parse_mode="HTML", reply_markup=kb
                    )

                elif command == "recommend":
                    from src.utils.formatting import recommend_multi_card
                    await query.edit_message_text("Analyzing the selected timeframe...", reply_markup=kb)
                    results = await asyncio.gather(
                        *[
                            analyze(tf_name, mode=_mode)
                            for _mode, tf_name in _analysis_specs(chat_id)
                        ],
                        return_exceptions=True,
                    )
                    analyses = [r for r in results if not isinstance(r, Exception)]
                    await query.edit_message_text(
                        recommend_multi_card(analyses), parse_mode="HTML", reply_markup=kb
                    )

        except Exception as e:
            err_str = str(e).lower()
            if "message is not modified" not in err_str:
                logger.error(f"refresh:{command} error: {e}")
                try:
                    await query.edit_message_text(
                        "The refresh could not be completed. Please try again in a moment.", reply_markup=kb
                    )
                except Exception:
                    pass
        return

    # ── All analysis callbacks — blocked when market is closed ─────────────────
    await query.answer()

    tf      = data.split(":")[1] if ":" in data else _get_tf(context, chat_id)
    command = data.split(":")[0]          # e.g. "signal", "trend", "analyze" …
    kb      = refresh_keyboard(command, tf)
    context.user_data["timeframe"] = tf
    await _prepare_callback_panel(context, chat_id, command, query.message)

    if not _is_open():
        try:
            await query.edit_message_text(_closed_text(), parse_mode="HTML",
                                          reply_markup=kb)
        except Exception:
            pass
        return

    if data.startswith("recommend:"):
        await query.edit_message_text("Analyzing the selected timeframe…", reply_markup=kb)
        try:
            from src.utils.formatting import recommend_multi_card as _rmc
            import re as _re
            results = await asyncio.gather(
                *[
                    analyze(tf_name, mode=_mode)
                    for _mode, tf_name in _analysis_specs(chat_id)
                ],
                return_exceptions=True,
            )
            analyses = [r for r in results if not isinstance(r, Exception)]
            card = _rmc(analyses)
            try:
                await query.edit_message_text(card, parse_mode="HTML", reply_markup=kb)
            except Exception as html_err:
                logger.warning(f"callback recommend HTML error (falling back to plain): {html_err}")
                import re as _re2
                plain = _re2.sub(r"<[^>]+>", "", card).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
                await query.edit_message_text(plain, reply_markup=kb)
        except Exception as e:
            logger.error(f"callback recommend: {e}")
            await query.edit_message_text("The scan could not be completed. Please try again in a moment.",
                                          reply_markup=kb)

    elif data.startswith("analyze:"):
        await query.edit_message_text(f"Analysing {tf}…", reply_markup=kb)
        try:
            a = await analyze(
                tf, mode=_analysis_mode_for_timeframe(chat_id, tf)
            )
            await query.edit_message_text(
                analysis_card(a, account_id=chat_id),
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception as e:
            logger.error(f"callback analyze: {e}")
            await query.edit_message_text("The analysis could not be completed. Please try again.",
                                          reply_markup=kb)

    elif data.startswith("signal:"):
        await query.edit_message_text("Scanning for a trade setup…", reply_markup=kb)
        try:
            analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
            a = await analyze(tf, mode=analysis_mode)
            await query.edit_message_text(signal_card(a), parse_mode="HTML",
                                          reply_markup=kb)
        except Exception as e:
            logger.error(f"callback signal: {e}")
            await query.edit_message_text("The signal scan could not be completed. Please try again.",
                                          reply_markup=kb)

    elif data.startswith("trend:"):
        await query.edit_message_text("Assessing the trend…", reply_markup=kb)
        try:
            analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
            a = await analyze(tf, mode=analysis_mode)
            await query.edit_message_text(trend_card(a), parse_mode="HTML",
                                          reply_markup=kb)
        except Exception as e:
            logger.error(f"callback trend: {e}")
            await query.edit_message_text("The trend assessment could not be completed. Please try again.",
                                          reply_markup=kb)

    elif data.startswith("levels:"):
        await query.edit_message_text("Calculating key levels…", reply_markup=kb)
        try:
            analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
            a = await analyze(tf, mode=analysis_mode)
            await query.edit_message_text(levels_card(a), parse_mode="HTML",
                                          reply_markup=kb)
        except Exception as e:
            logger.error(f"callback levels: {e}")
            await query.edit_message_text("The key levels could not be calculated. Please try again.",
                                          reply_markup=kb)

    elif data.startswith("outlook:"):
        await query.edit_message_text("Generating the market outlook…", reply_markup=kb)
        try:
            analysis_mode = _analysis_mode_for_timeframe(chat_id, tf)
            a = await analyze(tf, mode=analysis_mode)
            await query.edit_message_text(outlook_card(a), parse_mode="HTML",
                                          reply_markup=kb)
        except Exception as e:
            logger.error(f"callback outlook: {e}")
            await query.edit_message_text("The market outlook could not be generated. Please try again.",
                                          reply_markup=kb)


def register_callback_handlers(app: Application) -> None:
    app.add_handler(CallbackQueryHandler(handle_callback))
