---
name: Gold Bot Market Data Integrity
description: Rules for preserving trustworthy candle boundaries and liquidity evidence.
---

Higher-timeframe aggregation must use complete UTC-aligned provider candles and discard partial edge buckets. Liquidity sweeps must compare the current wick with the prior range, never a range containing that same wick.

**Why:** Positional grouping can shift H4/M3 candles when a response begins mid-bucket, and including the current candle makes a strict sweep test impossible while still looking plausible in reports.

**How to apply:** Keep timestamps aligned with filtered OHLCV rows, reject incomplete aggregation buckets, and use the prior completed range for sweep detection. Treat simulated or stale candles as unavailable for actionable plans. Manual Telegram refreshes should preserve recent candle history, invalidate only the live quote, and rely on short timeframe TTLs so the card stays responsive without fabricating an incomplete candle. User-facing analysis results should expire quickly and display the latest candle timestamp so live quote freshness is not confused with candle freshness.

Twelve Data may include the currently forming bar for higher intervals. Diagnostics must identify a bar by its open time and report whether `open + interval` is past the current time; only completed-bar close times can be used for freshness age.

**Why:** A live hourly response included the active H1 candle, so treating its projected close as already completed produced a misleading negative age.

**How to apply:** Label forming bars explicitly in logs and keep the completed-candle filter authoritative for all signal calculations.

For live XAU/USD, Swissquote is the sole executable spot reference and the user selected Twelve Data Basic for native spot candles. Yahoo GC=F is historical-replay-only. Do not use synthetic or futures-based candles for actionable live signals. Respect the free plan's daily budget and freshness checks. GoldAPI disagreement must not gate or delay entry analysis. If Swissquote is unavailable, Twelve Data is over quota/stale, or the two sources materially disagree, fail closed rather than substituting another live source.

**Why:** The user selected Swissquote because it matched their MT5 quote, then chose the free Twelve Data plan to replace delayed Yahoo candles without authorizing a paid plan.

**How to apply:** Keep entry and exit quote checks on Swissquote; use only Twelve Data's verified XAU/USD series for live candles. Keep its API key in Replit Secrets, never logs. Preserve the provider quota, candle-age, symbol, and quote-agreement guards; Yahoo may remain only for explicitly labeled historical replay.

Keep the shared minute-candle refresh at 128 seconds for continuous free-tier operation. Faster 30- or 60-second refreshes require a time-bounded, quota-aware schedule; do not reduce the interval all day just to make candles fresher.

**Why:** A continuous 60-second request cadence alone would exceed the Basic daily request allowance, and the user chose the existing 128-second cadence to protect free credits.

**How to apply:** Preserve the 128-second interval unless the user authorizes a faster window with a daily budget and safe fallback. Keep the 5-second scanner independent and continue failing closed on stale candles.