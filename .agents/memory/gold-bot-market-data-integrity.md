---
name: Gold Bot Market Data Integrity
description: Rules for preserving trustworthy candle boundaries and liquidity evidence.
---

Higher-timeframe aggregation must use complete UTC-aligned provider candles and discard partial edge buckets. Liquidity sweeps must compare the current wick with the prior range, never a range containing that same wick.

**Why:** Positional grouping can shift H4/M3 candles when a response begins mid-bucket, and including the current candle makes a strict sweep test impossible while still looking plausible in reports.

**How to apply:** Keep timestamps aligned with filtered OHLCV rows, reject incomplete aggregation buckets, and use the prior completed range for sweep detection. Treat simulated or stale candles as unavailable for actionable plans. Manual Telegram refreshes should preserve recent candle history, invalidate only the live quote, and rely on short timeframe TTLs so the card stays responsive without fabricating an incomplete candle. User-facing analysis results should expire quickly and display the latest candle timestamp so live quote freshness is not confused with candle freshness.

For live XAU/USD, Swissquote remains the sole executable spot reference. The user authorized replacing Yahoo GC=F candles; keep Yahoo only until a replacement is verified and configured. Do not use synthetic or futures-based candles for actionable signals after the switch. GoldAPI disagreement must not gate or delay entry analysis. If Swissquote itself is unavailable or inconsistent with the recent reference, fail closed rather than substituting GoldAPI or futures as an executable spot quote.

**Why:** The user selected Swissquote alone because it matched their MT5 quote and explicitly authorized replacing Yahoo candles to address candle delays.

**How to apply:** Keep entry analysis and open-trade price checks on Swissquote. Before replacing Yahoo, verify the alternative provides XAU/USD candles at the selected interval, has provider timestamps and acceptable rate limits, and can be called by the bot. Do not activate a guessed or unverified feed; preserve freshness and structure validation independently of GoldAPI.