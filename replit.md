# Gold Analysis Bot

A Telegram bot for XAU/USD (gold) trading analysis. It monitors market conditions, scans for trade setups, sends alerts, generates annotated charts, and tracks active trades — all delivered via Telegram.

## How to run

The bot runs via the **Gold Analysis Bot** workflow:
```
cd artifacts/gold-bot && GOLD_BOT_STATE_BACKEND=postgres uv run --with-requirements requirements.txt python main.py
```

Only one instance can run at a time (Telegram long-polling limitation).
The Reserved VM uses this same run command. When Replit supplies `PORT`, the bot
also serves `GET /` with `200 OK` for deployment readiness; local console runs
without `PORT` do not start an HTTP listener.

## Publishing

The deployable **Gold Analysis Bot** app is registered at
`artifacts/gold-analysis-app`. Its production service launches the existing
Python bot from `artifacts/gold-bot`; its artifact manifest, not the root
`.replit` run command, controls that production command. Choose a Reserved VM
Background Worker and keep only one Telegram polling process active.
The wrapper preview is a static page served by Python's standard library and
has no Node package dependencies. Do not make its development workflow launch
the Telegram polling bot.

## Secrets

| Secret | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | From @BotFather on Telegram |
| `GOOGLE_AI_KEY` | Google AI (Gemini) API key |
| `ALLOWED_USER_ID` | Your numeric Telegram user ID (preferred, more secure) |
| `ALLOWED_USERNAME` | Fallback if `ALLOWED_USER_ID` is not set (defaults to `nailythachad`) |

To find your `ALLOWED_USER_ID`: send `/start` to the bot and check the workflow logs — it prints `User: @username (id=XXXXXXX)`.

## Stack

- Python 3.11 via `uv`
- `python-telegram-bot` 20.7 (long polling + job queue)
- Google Gemini API for AI-powered analysis
- APScheduler for periodic jobs (alerts every 15s, cache refresh every 60s, market summary every 4h)
- Bot state is stored in the managed PostgreSQL database when the workflow or
  deployment sets `GOLD_BOT_STATE_BACKEND=postgres`. Existing JSON state is
  imported only into empty database keys and remains as a local recovery mirror.

## Entry strategy

The active XAU/USD analysis engine uses weighted context/setup/refinement
timeframes, selected from the active mode and the user's setup timeframe.
Its six configurable score groups are market structure (25), entry location
(20), price action (15), trend/momentum (15), liquidity/breakout/retest (15),
and volatility/execution (10). EMA20/50, RSI14, MACD, and ATR14 support the
evidence; none is a mandatory standalone gate. Missing or unverified data
earns no points.

The engine recognizes pullbacks, liquidity sweeps, breakouts, breakout-retests,
and support/resistance reactions. Stops use structural invalidation plus the
mode/timeframe ATR buffer. Targets use the nearest opposing confirmed structure
after a mode-specific R:R and available-spread check. Preferred R:R is an aim,
not a ceiling: a farther TP1 is allowed when it is the nearest confirmed
structure, and insufficient room is rejected rather than forced.
Reject invalid stops, obstructed or undersized targets, stale data, material
conflict, excessive volatility, and missed entries. `EARLY` is provisional;
only `MODERATE`/`STRONG` produces BUY/SELL. Otherwise remain `WAIT`.

Before timeframe scaling, the active mode stop-distance floors are 1.0 ATR
(Scalp), 1.1 ATR (Intraday), 1.25 ATR (Swing), and 1.5 ATR (Position).
Structural invalidation may require a wider stop; the mode cap and target
quality checks still reject plans that cannot support it. Legacy
`sl_mult_override` settings do not control normal live weighted analysis.

Chart-photo analysis uses the same deterministic, mode-specific TP/SL validator
before showing an actionable setup. If selected-timeframe ATR14, structural
invalidation, or opposing chart structure is unreadable, return `WAIT`. Image
analysis does not report dollar P/L or live execution costs without account and
broker contract details.

Modes retain their existing timeframe scope and holding windows:

| Mode | Selectable timeframes | Typical intent |
|---|---|---|
| Scalp | M1, M3, M5, M15, M30, H1 | Short-term momentum and local structure |
| Intraday | M15, M30, H1 | Session/day moves |
| Swing | H1, H4, D1 | Multi-day moves and wider structure |
| Position | D1, W1, MN1 | Longer-horizon structure |

Each mode/timeframe resolves its own pivot scale, lookback, pullback depth,
extension limit, ATR stop buffer/cap, target room, and expected holding bars.
Each mode also configures score/category thresholds, timeframe weights,
breakout/sweep lookbacks, volatility and spread screens, minimum/preferred
R:R, and holding constraints. Combined mode remains a coordinator that resolves
the Scalp and Intraday alert streams independently. Invalid explicit
modes/timeframes fail rather than silently inheriting a different profile.

TP/SL settings can be overridden independently by mode with environment
variables. Use `XAU_SCALP_`, `XAU_INTRADAY_`, `XAU_SWING_`, or
`XAU_POSITION_` followed by `ATR_PERIOD`, `STOP_BUFFER_ATR`,
`MINIMUM_STOP_BUFFER_ATR`, `MINIMUM_STOP_ATR`, `MAXIMUM_STOP_ATR`, `MINIMUM_TARGET_RR`, or
`PREFERRED_TARGET_RR`. Defaults enforce at least 1.5R; the Scalp minimum is
1.5R and its preferred target is 2R. Overrides must be positive, finite, and
cannot reduce the minimum below the effective mode floor; preferred R:R must
remain at or above that minimum. Scalp's base stop floor is 1.00 ATR; timeframe
scaling and actual structural invalidation may require more room.
No dollar TP/SL amount is hardcoded.

If the structure-plus-buffer stop exceeds the cap, only the discretionary
buffer may be reduced, never structural invalidation or the volatility floor.
The minimum buffer defaults to 0.05 ATR plus available half-spread, cannot exceed
the regular buffer, and is configurable independently per mode. Cent rounding
is revalidated. If even that minimum safe stop cannot fit, remain WAIT and show
the required stop, maximum allowed stop, and rejection reason. Targets continue
to require actual opposing structure and the mode's minimum cost-adjusted R:R.

Optional execution-cost inputs are mode-specific:
`XAU_SCALP_COMMISSION_RATE` / `XAU_SCALP_SLIPPAGE_PER_OZ` (and the matching
`INTRADAY`, `SWING`, or `POSITION` prefixes). Commission is a fraction of
notional charged on each side; slippage is a price estimate per ounce per side.
Configured costs are included in the minimum net R:R check. Missing values are
reported as unavailable rather than assumed to be known broker costs.

Global account-risk limits remain controlled by `XAU_RISK_PER_TRADE_FRACTION`,
`XAU_MAX_SUGGESTED_RISK_FRACTION`, and `XAU_MAX_TOTAL_RISK_FRACTION`. A mode can
use its own risk fraction with, for example,
`XAU_SCALP_RISK_PER_TRADE_FRACTION`; it cannot exceed the global suggested-risk
cap. Position sizing and net dollar P&L require actual account equity, broker
contract size, lot constraints, commission, and slippage. Until those values
are supplied, alerts report dollar P&L as unavailable rather than treating a
price move as a dollar return. Leverage affects margin, not price-based P&L.

The bot sends analysis alerts and tracks plans; it does not connect to a broker
or submit orders. It therefore cannot determine broker-specific contract/tick
specifications, position size, account equity, commission, or slippage. Do not
present its alerts as broker-sized orders or claim account-wide daily-loss/open-
risk enforcement.

Historical replay uses real completed candles, but the available history is a
futures proxy normalized to spot—not executable broker XAU/USD data. The feed
does not contain historical bid/ask spread, commissions, slippage, or lot size.
Replay metrics are first-touch estimates before costs, not net P&L; forward
testing and old-strategy comparisons require suitable execution-cost data.

The saved trade history does not include the OHLCV candles needed to replay this
strategy. Do not present the old trade summaries as a backtest of the new
strategy, and do not claim profitability or superiority without suitable
historical evidence.

## User preferences

- Keep HTTP client request logging below INFO level (httpx/httpcore set to WARNING) to avoid leaking bot token from query params in logs.

## Analysis data boundary

The active decision uses its configured context, setup, and optional
refinement timeframes. Only completed, fresh, verified spot candles from the
required context and setup roles can support an actionable signal. Missing,
stale, simulated, or unverified data must not create positive evidence.
Legacy report fields remain for client compatibility; they must not create
synthetic macro, intermarket, or institutional conviction.

Live analysis candles come from Yahoo Finance's GC=F series. The existing
normalization uses the current Swissquote spot quote only when the futures-to-
spot basis passes its validation; Swissquote remains the only executable quote
and is used for open-trade checks. The analysis engine continues to require
completed, fresh, validated candles and the same signal rules.

Optional refinement data can add context only when validated; otherwise it is
treated as missing. The Scalp/Intraday coordinator keeps separate alert
streams and applies each stream's own mode profile.
