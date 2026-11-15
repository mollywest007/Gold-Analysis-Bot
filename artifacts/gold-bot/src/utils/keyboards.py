from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from src.analysis.modes import MODES


def refresh_keyboard(command: str, tf: str = "all") -> InlineKeyboardMarkup:
    """Single Refresh button — tapping re-runs the same card in place."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data=f"refresh:{command}:{tf}")]
    ])


def alerts_keyboard(is_on: bool) -> InlineKeyboardMarkup:
    """Show explicit alert state controls instead of an ambiguous toggle."""
    state = "ON" if is_on else "OFF"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🔔 Alerts: {state}", callback_data="alerts:status")],
        [
            InlineKeyboardButton("✅ Turn alerts ON", callback_data="alerts:on"),
            InlineKeyboardButton("🔕 Turn alerts OFF", callback_data="alerts:off"),
        ],
        [InlineKeyboardButton("⬅️ Main menu", callback_data="menu:home")],
    ])


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Compact in-chat dashboard for the gold-analysis features."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Analyze XAU/USD", callback_data="menu:analyze")],
        [
            InlineKeyboardButton("🎯 Entry Confirmation", callback_data="menu:confirmation"),
            InlineKeyboardButton("📡 Live Signal", callback_data="menu:signal"),
        ],
        [
            InlineKeyboardButton("📈 Trend", callback_data="menu:trend"),
            InlineKeyboardButton("📍 Key Levels", callback_data="menu:levels"),
        ],
        [
            InlineKeyboardButton("🧭 Outlook", callback_data="menu:outlook"),
            InlineKeyboardButton("✨ Recommend", callback_data="menu:recommend"),
        ],
        [
            InlineKeyboardButton("🔒 Active Trades", callback_data="menu:active"),
            InlineKeyboardButton("📚 Trade History", callback_data="menu:history"),
        ],
        [
            InlineKeyboardButton("🖼️ AI Chart", callback_data="menu:chart"),
            InlineKeyboardButton("📰 Gold News", callback_data="menu:news"),
        ],
        [
            InlineKeyboardButton("🔔 Alerts", callback_data="menu:alerts"),
            InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
        ],
        [InlineKeyboardButton("❔ Help", callback_data="menu:help")],
    ])


def settings_keyboard(
    current_tf: str,
    current_mode: str = "intraday",
    combined_timeframes: dict[str, str] | None = None,
) -> InlineKeyboardMarkup:
    tf_options = MODES.get(current_mode, MODES["intraday"]).scan_timeframes
    tf_buttons = []
    row = []
    for tf in tf_options:
        label = f"[{tf}]" if tf == current_tf else tf
        row.append(InlineKeyboardButton(label, callback_data=f"set_tf:{tf}"))
        if len(row) == 3:
            tf_buttons.append(row)
            row = []
    if row:
        tf_buttons.append(row)

    mode_buttons = []
    mode_row = []
    for mode_cfg in MODES.values():
        mode = mode_cfg.name
        label = f"{mode_cfg.emoji} {mode_cfg.label}"
        mode_row.append(InlineKeyboardButton(
            f"[{label}]" if mode == current_mode else label,
            callback_data=f"set_mode:{mode}",
        ))
        if len(mode_row) == 2:
            mode_buttons.append(mode_row)
            mode_row = []
    if mode_row:
        mode_buttons.append(mode_row)

    if current_mode == "scalp_interval":
        if combined_timeframes is None:
            combined_timeframes = {"scalp": "M15", "interval": "H1"}

        def _stream_buttons(stream: str, options: list[str]) -> list[list[InlineKeyboardButton]]:
            buttons = []
            stream_row = []
            selected = combined_timeframes.get(stream)
            for option in options:
                label = f"[{option}]" if option == selected else option
                stream_row.append(
                    InlineKeyboardButton(
                        label,
                        callback_data=f"set_combo_tf:{stream}:{option}",
                    )
                )
                if len(stream_row) == 3:
                    buttons.append(stream_row)
                    stream_row = []
            if stream_row:
                buttons.append(stream_row)
            return buttons

        tf_buttons = [
            [InlineKeyboardButton("Scalp alerts timeframe", callback_data="settings:tf_header")],
            *_stream_buttons("scalp", MODES["scalp"].scan_timeframes),
            [InlineKeyboardButton("Intra-hour alerts timeframe", callback_data="settings:tf_header")],
            *_stream_buttons("interval", MODES["intraday"].scan_timeframes),
        ]

    rows = [
        [InlineKeyboardButton("-- Analysis Mode --", callback_data="settings:mode_header")],
        *mode_buttons,
        [InlineKeyboardButton("-- Timeframe --", callback_data="settings:tf_header")],
        *tf_buttons,
        [InlineKeyboardButton("Back", callback_data="settings:back")],
    ]
    return InlineKeyboardMarkup(rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="back:main")]])
